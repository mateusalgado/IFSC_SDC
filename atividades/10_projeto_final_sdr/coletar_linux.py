#!/usr/bin/env python3
"""Coleta de bancada Pluto TX + RTL-SDR RX no mesmo Linux.

python coletar_linux.py --simular
python coletar_linux.py --executar --nota '2 m, antenas ..., ambiente ...'

Não representa a competição oficial (que exige computadores distintos).
Nunca instala drivers, muda regras USB, publica arquivos ou usa o RX do Pluto.
"""
import argparse
from datetime import datetime
import hashlib
import importlib.metadata
import json
import math
import multiprocessing as mp
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import time
import traceback
import uuid
import zipfile

import numpy as np
from scipy.signal import resample_poly

from coleta_analise import analisar, salvar_json
from sdrlink import quadro, radio
from sdrlink.modem import Config, amostras_do_quadro, modular

RAIZ = Path(__file__).resolve().parent
MENSAGEM_REF = b"HELLO WORLD MANDRIAUM"


def agora():
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def evento(arquivo, **dados):
    arquivo.write(json.dumps({"horario": agora(), **dados}, ensure_ascii=False) + "\n")
    arquivo.flush()


def forma_referencia(sps):
    """Reprodução dos bits e rampas do pluto_tx_ook_v2.py, sem importar seu TX."""
    payload = MENSAGEM_REF
    bits = np.concatenate([quadro.CABECALHO_SINC,
                           quadro.bytes_para_bits(bytes([len(payload)]) + payload + bytes([quadro.crc8(payload)])),
                           np.zeros(quadro.BITS_GUARDA, dtype=np.uint8)])
    x = np.repeat(bits.astype(float), sps)
    rampa = max(1, int(sps * 0.1))
    sobe = 0.5 * (1 - np.cos(np.pi * np.arange(rampa) / rampa))
    anterior = 0
    for i, bit in enumerate(bits):
        if bit != anterior:
            x[i*sps:i*sps+rampa] = sobe if bit else sobe[::-1]
        anterior = bit
    return x.astype(np.complex64)


def montar_lote(meta, primeira_seq, tamanho=None):
    cfg = Config(meta["esquema"], meta["pulso"])
    fs, rb = meta["fs_tx"], meta["rb"]
    sps = round(fs / rb)
    if abs(sps - fs / rb) > 1e-9:
        raise ValueError("A taxa de bits deve dividir a amostragem TX")
    ref = meta.get("referencia", False)
    exemplar = forma_referencia(sps) if ref else None
    comprimento = len(exemplar) if ref else amostras_do_quadro(quadro.bits_do_quadro(128, False), sps, cfg) + quadro.BITS_GUARDA * sps
    # Buffer fixo de aproximadamente 0,25 s; o hardware exige mesmo tamanho.
    tamanho = tamanho or max(comprimento, math.ceil(fs * 0.25 / comprimento) * comprimento)
    n = tamanho // comprimento
    if primeira_seq + n > 65536:
        raise ValueError("Ensaio excedeu 65.536 sequências; dividir em novos ensaios")
    x = np.zeros(tamanho, dtype=np.complex64)
    pacotes = []
    for j, seq in enumerate(range(primeira_seq, primeira_seq + n)):
        payload = MENSAGEM_REF if ref else quadro.payload_prbs(seq, 128, meta["semente"])
        y = exemplar if ref else modular(quadro.montar(seq, payload), sps, cfg)
        ini = j * comprimento
        x[ini:ini+len(y)] = y
        pacotes.append({"seq": seq, "payload_hex": payload.hex(), "inicio_amostra_buffer": ini})
    x *= np.exp(2j * np.pi * meta["desloc"] / fs * np.arange(len(x))).astype(np.complex64)
    return x, pacotes


def abrir_rtl(meta, ppm=None):
    radio.preparar_bibliotecas()
    from rtlsdr import RtlSdr
    sdr = RtlSdr(device_index=meta["rtl_index"])
    try:
        sdr.sample_rate = meta["fs_rx"]
        sdr.gain = meta["ganho_rx"]
        correcao = meta["ppm"] if ppm is None else ppm
        if correcao != sdr.freq_correction:
            sdr.freq_correction = correcao
        sdr.center_freq = meta["freq"]
        return sdr
    except BaseException:
        sdr.close()
        raise


def abrir_pluto(meta):
    radio.preparar_bibliotecas()
    import adi
    sdr = adi.Pluto(meta["uri"]) if meta["uri"] else adi.Pluto()
    try:
        # pyadi-iio usa este contexto em ambas as versões da libiio.
        sdr._ctx.set_timeout(5000)
        sdr.sample_rate = int(meta["fs_tx"])
        sdr.tx_rf_bandwidth = int(meta["fs_tx"])
        sdr.tx_lo = int(meta["freq"])
        sdr.tx_hardwaregain_chan0 = meta["ganho_tx"]
        sdr.tx_cyclic_buffer = False
        return sdr
    except BaseException:
        sdr.close()
        raise


def capturar(pasta, meta, pronto):
    """Processo separado: a geração TX não bloqueia a gravação USB do RTL."""
    pasta = Path(pasta)
    sdr = None
    status = {"inicio": agora(), "completa": False, "bytes": 0, "fs_hz": meta["fs_rx"]}
    alvo = int(round((meta["segundos"] + 8) * meta["fs_rx"])) * 2
    try:
        sdr = abrir_rtl(meta)
        status["ganho_real_db"] = float(sdr.gain)
        status["fs_hz"] = float(sdr.sample_rate)
        sdr.read_bytes(2 * 262144)
        with (pasta / "sinal.cu8").open("wb") as out, (pasta / "blocos_rx.jsonl").open("w") as blocos:
            primeiro = True

            def callback(dados, _):
                nonlocal primeiro
                bloco = bytes(dados)[:alvo-status["bytes"]]
                try:
                    out.write(bloco)
                    status["bytes"] += len(bloco)
                    instante = time.monotonic()
                    evento(blocos, bytes_acumulados=status["bytes"], monotonic=instante)
                    if primeiro:
                        primeiro = False
                        status["primeiro_bloco_monotonic"] = instante
                        pronto.send({"pronto": True})
                    status["ultimo_bloco_monotonic"] = instante
                    if status["bytes"] >= alvo:
                        sdr.cancel_read_async()
                except Exception:
                    status["erro"] = traceback.format_exc()
                    sdr.cancel_read_async()

            sdr.read_bytes_async(callback, 2 * 262144)
        status["completa"] = status["bytes"] == alvo and "erro" not in status
    except Exception:
        status["erro"] = traceback.format_exc()
        try:
            pronto.send({"erro": status["erro"]})
        except (BrokenPipeError, OSError):
            pass
    finally:
        if sdr is not None:
            sdr.close()
        status["fim"] = agora()
        status["duracao_amostras_s"] = status["bytes"] / (2 * status["fs_hz"])
        if "ultimo_bloco_monotonic" in status:
            status["intervalo_primeiro_ultimo_bloco_s"] = status["ultimo_bloco_monotonic"] - status["primeiro_bloco_monotonic"]
        salvar_json(pasta / "captura.json", status)
        pronto.close()


def executar_radio(pasta, meta):
    sdr = abrir_pluto(meta)
    processo = None
    resultado = {"completa": False, "inicio": agora(), "buffers": 0, "pacotes": 0}
    try:
        x, pacotes = montar_lote(meta, 0)
        tamanho = len(x)
        ctx = mp.get_context("spawn")
        rx, tx = ctx.Pipe(duplex=False)
        processo = ctx.Process(target=capturar, args=(str(pasta), meta, tx))
        processo.start()
        tx.close()
        if not rx.poll(20):
            raise TimeoutError("RTL-SDR não iniciou captura em 20 s")
        pronto = rx.recv()
        rx.close()
        if not pronto.get("pronto"):
            raise RuntimeError(pronto.get("erro", "Captura não iniciou"))
        time.sleep(1)  # referência de ruído inicial, gravada antes de transmitir
        inicio = time.monotonic()
        fim = inicio + meta["segundos"]
        resultado["inicio_envio_monotonic"] = inicio
        with (pasta / "tx.jsonl").open("w") as log:
            while time.monotonic() + tamanho / meta["fs_tx"] < fim:
                if not processo.is_alive():
                    raise RuntimeError("Captura terminou antes do fim do TX")
                antes = time.monotonic()
                evento(log, evento="buffer_tentativa", indice=resultado["buffers"],
                       primeira_seq=pacotes[0]["seq"], amostras=tamanho, inicio_monotonic=antes)
                sdr.tx(radio.AMPLITUDE * x)
                evento(log, evento="buffer_aceito", indice=resultado["buffers"],
                       inicio_monotonic=antes, fim_monotonic=time.monotonic(),
                       amostras=tamanho, pacotes=pacotes)
                resultado["buffers"] += 1
                resultado["pacotes"] += len(pacotes)
                x, pacotes = montar_lote(meta, resultado["pacotes"], tamanho)
            # Drena a fila inclusive nos backends que só enviam o bloco na
            # chamada seguinte. Os blocos de silêncio não contam como pacotes.
            for _ in range(6):
                sdr.tx(np.zeros(tamanho, dtype=np.complex64))
            time.sleep(2)
            evento(log, evento="fim_envio", fim_monotonic=time.monotonic())
        resultado["completa"] = resultado["buffers"] > 0
    finally:
        resultado["fim"] = agora()
        try:
            sdr.tx_destroy_buffer()
        finally:
            sdr.close()
            if processo is not None:
                processo.join(timeout=12)
                if processo.is_alive():
                    processo.terminate()
                    processo.join(timeout=5)
                    resultado["completa"] = False
                    resultado["erro_captura"] = "timeout; captura parcial preservada"
                if not (pasta / "captura.json").exists():
                    salvar_json(pasta / "captura.json", {"completa": False, "erro": "processo interrompido"})
            salvar_json(pasta / "transmissao.json", resultado)
    cap = json.loads((pasta / "captura.json").read_text())
    if not cap["completa"]:
        raise RuntimeError("Captura incompleta; veja captura.json")


def simular_radio(pasta, meta):
    """Mesmos moduladores, quadro, arquivo CU8 e analisador, sem importar drivers."""
    rng = np.random.default_rng(987)
    fs = int(meta["fs_rx"])
    razao = math.gcd(fs, int(meta["fs_tx"]))

    def gravar(out, y):
        ruido = 0.004 * (rng.standard_normal(len(y)) + 1j*rng.standard_normal(len(y)))
        z = y + ruido
        iq = np.empty(2*len(z), dtype=np.uint8)
        iq[::2] = np.clip(np.rint(z.real*127.5+127.5), 0, 255)
        iq[1::2] = np.clip(np.rint(z.imag*127.5+127.5), 0, 255)
        out.write(iq.tobytes())

    seq = amostras = 0
    with (pasta / "sinal.cu8").open("wb") as out, (pasta / "tx.jsonl").open("w") as log:
        gravar(out, np.zeros(fs, dtype=np.complex64))
        while amostras < meta["segundos"] * meta["fs_tx"]:
            x, pacotes = montar_lote(meta, seq)
            y = resample_poly(x, fs//razao, int(meta["fs_tx"])//razao)
            # CFO residual e fase desconhecida; sem conhecimento do RX sobre o payload.
            y *= 0.5 * np.exp(1j*(0.7 + 2*np.pi*100*np.arange(len(y))/fs))
            gravar(out, y)
            evento(log, evento="buffer_aceito", amostras=len(x), pacotes=pacotes, simulado=True)
            seq += len(pacotes)
            amostras += len(x)
        gravar(out, np.zeros(fs, dtype=np.complex64))
    salvar_json(pasta / "captura.json", {"completa": True, "fs_hz": fs, "simulado": True,
                                        "bytes": (pasta / "sinal.cu8").stat().st_size})
    salvar_json(pasta / "transmissao.json", {"completa": True, "simulado": True, "pacotes": seq})


def calibrar(pasta, meta, aquecimento):
    """Tom com liga/desliga para distinguir o Pluto de emissores vizinhos."""
    from calibrar_ppm import medir_linha
    sdr = abrir_pluto(meta)
    rtl = None
    resultado = {"inicio": agora(), "ppm_inicial": meta["ppm"], "iteracoes": [], "completa": False}
    try:
        rtl = abrir_rtl(meta)
        resultado["ganho_rx_real_db"] = float(rtl.gain)
        print(f"Aquecendo o RTL-SDR por {aquecimento:g} s...", flush=True)
        fim = time.monotonic() + aquecimento
        ultima = -1
        while time.monotonic() < fim:
            restante = int(fim-time.monotonic())
            if restante // 60 != ultima:
                print(f"  Faltam aproximadamente {restante//60+1} min.", flush=True)
                ultima = restante // 60
            rtl.read_bytes(2*262144)
            time.sleep(min(1, max(0, fim-time.monotonic())))
        off = np.asarray(rtl.read_samples(1 << 20))
        off -= off.mean()
        espectro_off = np.abs(np.fft.fft(off*np.hanning(len(off))))**2
        fs_tx = meta["fs_tx"]
        t = np.arange(int(fs_tx * 0.02)) / fs_tx
        tom = 0.5 * radio.AMPLITUDE * np.exp(2j*np.pi*meta["desloc"]*t)
        sdr.tx_cyclic_buffer = True
        sdr.tx(tom)
        time.sleep(0.5)
        ppm = meta["ppm"]
        busca = 120e3  # inclui os dois dongles antigos; valida presença pelo liga/desliga
        for i in range(4):
            linha, nivel = medir_linha(rtl, meta["desloc"], busca)
            if i == 0:
                on = np.asarray(rtl.read_samples(1 << 20))
                on -= on.mean()
                espectro_on = np.abs(np.fft.fft(on*np.hanning(len(on))))**2
                f = np.fft.fftfreq(len(on), 1/meta["fs_rx"])
                faixa = np.abs(f-linha) < 1000
                ganho_db = 10*np.log10((espectro_on[faixa].sum()+1e-30)/(espectro_off[faixa].sum()+1e-30))
                resultado["aumento_tom_liga_desliga_db"] = float(ganho_db)
                if ganho_db < 6 or nivel < 15:
                    raise RuntimeError("Calibração inconclusiva: tom não se destacou ao ligar o Pluto. Verifique URI, antenas e montagem.")
            erro = (meta["desloc"]-linha)/(meta["freq"]+meta["desloc"])*1e6
            resultado["iteracoes"].append({"ppm": ppm, "linha_hz": float(linha), "nivel_db": float(nivel)})
            novo = ppm + round(erro)
            if novo == ppm:
                break
            ppm = novo
            if abs(ppm) > 200:
                raise RuntimeError("Correção maior que 200 ppm; calibração rejeitada")
            rtl.freq_correction = ppm
            rtl.center_freq = meta["freq"]
            busca = 15e3
        residuos = []
        for _ in range(10):
            linha, _ = medir_linha(rtl, meta["desloc"], 15e3)
            residuos.append(float(linha-meta["desloc"]))
            time.sleep(0.2)
        resultado.update(ppm_final=ppm, residuos_hz=residuos,
                         residuo_medio_hz=float(np.mean(residuos)),
                         residuo_desvio_hz=float(np.std(residuos)))
        if max(abs(r) for r in residuos) > 3000:
            raise RuntimeError("Offset residual acima de 3 kHz; calibração instável")
        resultado["completa"] = True
        print(f"Calibração: {ppm} ppm; residual {np.mean(residuos):+.0f} Hz", flush=True)
        return ppm
    finally:
        if rtl is not None:
            rtl.close()
        try:
            sdr.tx_destroy_buffer()
        finally:
            sdr.close()
            resultado["fim"] = agora()
            salvar_json(pasta / "calibracao.json", resultado)


def plano(perfil):
    itens = []
    for esquema in ("ook", "fsk", "dbpsk"):
        itens.append((f"checagem_{esquema}", esquema, "ret", 10e3, 5, 30, False))
    if perfil == "rapido":
        return itens
    itens.append(("referencia", "ook", "rampa", 10e3, 60, 30, True))
    for esquema, pulsos in (("ook", ("ret", "rampa")), ("fsk", ("ret", "gauss")), ("dbpsk", ("ret", "rrc"))):
        for pulso in pulsos:
            itens.append((f"base_{esquema}_{pulso}", esquema, pulso, 10e3, 60, 30, False))
    for rb in (20e3, 50e3, 100e3):
        for esquema, pulso in (("fsk", "gauss"), ("dbpsk", "rrc")):
            itens.append((f"taxa_{esquema}_{int(rb)}", esquema, pulso, rb, 15, 30, False))
    for ganho in (10, 20, 40):
        itens.append((f"ganho_dbpsk_{ganho}", "dbpsk", "ret", 20e3, 20, ganho, False))
    return itens


def executar_worker(args):
    pasta = Path(args.worker)
    meta = json.loads((pasta / "ensaio.json").read_text())
    if args.etapa == "calibrar":
        calibrar(pasta, meta, args.aquecimento)
    elif args.etapa == "capturar":
        executar_radio(pasta, meta)
    elif args.etapa == "simular":
        simular_radio(pasta, meta)
    else:
        analisar(pasta)


def chamar_worker(pasta, etapa, timeout, aquecimento=0):
    cmd = [sys.executable, str(Path(__file__).resolve()), "--worker", str(pasta),
           "--etapa", etapa, "--aquecimento", str(aquecimento)]
    log = pasta / f"{etapa}.log"
    # Grupo próprio: timeout/Ctrl+C também encerra o processo de captura filho.
    with log.open("w") as out:
        proc = subprocess.Popen(cmd, stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            limite = time.monotonic() + timeout
            aviso = time.monotonic() + 30
            while proc.poll() is None:
                if time.monotonic() > limite:
                    raise TimeoutError(f"{etapa}: excedeu {timeout:g} s; veja {log.name}")
                if time.monotonic() > aviso:
                    print(f"  {etapa} em andamento; log: {log}", flush=True)
                    aviso += 30
                time.sleep(0.2)
            if proc.returncode:
                raise RuntimeError(f"{etapa} terminou com código {proc.returncode}:\n{log.read_text()[-2500:]}")
        except BaseException:
            import signal
            # SIGINT permite o finally parar o TX; SIGKILL apenas se travado.
            try:
                os.killpg(proc.pid, signal.SIGINT)
                proc.wait(timeout=8)
            except (ProcessLookupError, subprocess.TimeoutExpired):
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()
            raise


def inventario(pasta):
    deps = {}
    for nome in ("numpy", "scipy", "pyadi-iio", "pylibiio", "pyrtlsdr"):
        try:
            deps[nome] = importlib.metadata.version(nome)
        except importlib.metadata.PackageNotFoundError:
            deps[nome] = None
    salvar_json(pasta / "ambiente.json", {"python": sys.version, "sistema": platform.platform(), "dependencias": deps})
    destino = pasta / "codigo"
    destino.mkdir()
    arquivos = [RAIZ / n for n in ("coletar_linux.py", "coleta_analise.py", "calibrar_ppm.py")]
    arquivos += sorted((RAIZ / "sdrlink").glob("*.py"))
    hashes = {}
    for f in arquivos:
        rel = f.relative_to(RAIZ)
        (destino / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(f, destino / rel)
        hashes[str(rel)] = hashlib.sha256(f.read_bytes()).hexdigest()
    salvar_json(pasta / "codigo_sha256.json", hashes)


def empacotar(pasta):
    manifesto = {}
    arquivos = sorted(p for p in pasta.rglob("*") if p.is_file() and p.name != "manifesto_sha256.json")
    for path in arquivos:
        h = hashlib.sha256()
        with path.open("rb") as f:
            for chunk in iter(lambda: f.read(8 << 20), b""):
                h.update(chunk)
        manifesto[str(path.relative_to(pasta))] = {"bytes": path.stat().st_size, "sha256": h.hexdigest()}
    salvar_json(pasta / "manifesto_sha256.json", manifesto)
    # Pacote leve para inspeção inicial. IQ permanece na pasta para Git LFS.
    zip_path = pasta.with_name(pasta.name + "_resumo.zip")
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        for path in sorted(pasta.rglob("*")):
            if path.is_file() and path.suffix != ".cu8":
                z.write(path, str(Path(pasta.name) / path.relative_to(pasta)))
    return zip_path


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    modo = ap.add_mutually_exclusive_group()
    modo.add_argument("--executar", action="store_true", help="executa no Linux com os dois rádios")
    modo.add_argument("--simular", action="store_true", help="verifica o fluxo sem drivers/radios; dados marcados como sintéticos")
    ap.add_argument("--perfil", choices=("rapido", "completo"), default="completo")
    ap.add_argument("--nota", default="", help="distância, antenas, orientação e ambiente")
    ap.add_argument("--distancia-m", type=float)
    ap.add_argument("--uri", default="", help="URI do Pluto; vazio usa a descoberta do pyadi-iio")
    ap.add_argument("--rtl-index", type=int, default=0)
    ap.add_argument("--ppm", type=int, default=86, help="ponto de partida; sempre recalibrado")
    ap.add_argument("--aquecimento", type=float, default=600, help="segundos; 0 somente se já aquecido")
    ap.add_argument("--freq", type=float, default=915e6)
    ap.add_argument("--desloc", type=float, default=200e3)
    ap.add_argument("--ganho-tx", type=float, default=-20)
    ap.add_argument("--saida", type=Path, default=RAIZ / "coletas")
    ap.add_argument("--worker", help=argparse.SUPPRESS)
    ap.add_argument("--etapa", choices=("calibrar", "capturar", "simular", "analisar"), help=argparse.SUPPRESS)
    args = ap.parse_args()
    if args.worker:
        executar_worker(args)
        return 0
    if not args.executar and not args.simular:
        ap.print_help()
        return 0
    if args.executar and sys.platform != "linux":
        ap.error("O modo de hardware deste coletor é para Linux")
    if args.executar and not args.nota.strip():
        ap.error("Informe --nota com distância, antenas e ambiente")
    if args.aquecimento < 0 or not -89.75 <= args.ganho_tx <= 0 or abs(args.ppm) > 200:
        ap.error("Aquecimento, ganho TX ou ppm fora da faixa aceita")
    if abs(args.desloc) > 500e3:
        ap.error("Use deslocamento entre -500 e +500 kHz para manter os sinais previstos dentro da banda RX")
    if args.distancia_m is not None and args.distancia_m <= 0:
        ap.error("A distância deve ser positiva")
    args.saida.mkdir(parents=True, exist_ok=True)
    nome = ("SIMULADO_" if args.simular else "COLETA_") + datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]
    pasta = args.saida / nome
    pasta.mkdir()
    (pasta / "ensaios").mkdir()
    itens = plano(args.perfil)
    fs_tx, fs_rx, desloc = (200000, 240000, 20000) if args.simular else (2000000, 2400000, args.desloc)
    base = {"simulado": args.simular, "uri": args.uri, "rtl_index": args.rtl_index,
            "freq": args.freq, "desloc": desloc, "fs_tx": fs_tx, "fs_rx": fs_rx,
            "ppm": args.ppm, "ganho_tx": args.ganho_tx, "ganho_rx": 30,
            "nota": args.nota, "distancia_m": args.distancia_m, "semente": 2026}
    estado = {"inicio": agora(), "simulado": args.simular, "status": "em_andamento",
              "escopo": "caracterização de bancada; não é prova oficial", "configuracao": base,
              "ensaios": [], "pendencias": []}
    salvar_json(pasta / "sessao.json", estado)
    codigo_saida = 0
    try:
        inventario(pasta)
        segundos = sum(3 if args.simular else t[4] + 8 for t in itens) + (0 if args.simular else 2*68)
        necessario = int(segundos * fs_rx * 2 + 1e9)
        if shutil.disk_usage(pasta).free < necessario:
            raise RuntimeError(f"Espaço insuficiente: reservar pelo menos {necessario/1e9:.1f} GB")
        print(f"Sessão: {pasta}\nPerfil: {args.perfil}; {len(itens)} ensaios iniciais.", flush=True)
        if args.simular:
            salvar_json(pasta / "calibracao.json", {"simulado": True, "ppm_final": 0,
                                                  "nota": "Não calibrou hardware; CFO sintético de 100 Hz."})
        else:
            salvar_json(pasta / "ensaio.json", base)
            chamar_worker(pasta, "calibrar", args.aquecimento + 120, args.aquecimento)
            base["ppm"] = json.loads((pasta / "calibracao.json").read_text())["ppm_final"]
        indice = 0
        repeticoes_adicionadas = False
        while indice < len(itens):
            nome, esquema, pulso, rb, duracao, ganho, ref = itens[indice]
            indice += 1
            meta = {**base, "id": nome, "esquema": esquema, "pulso": pulso, "rb": rb,
                    "segundos": 0.8 if args.simular else duracao, "ganho_rx": ganho, "referencia": ref}
            ensaio = pasta / "ensaios" / f"{indice:02d}_{nome}"
            ensaio.mkdir()
            salvar_json(ensaio / "ensaio.json", meta)
            print(f"[{indice}/{len(itens)}] {nome}: {rb/1000:g} kbit/s, {meta['segundos']:g} s", flush=True)
            registro = {"id": nome, "pasta": str(ensaio.relative_to(pasta)), "estado": "iniciado"}
            estado["ensaios"].append(registro)
            salvar_json(pasta / "sessao.json", estado)
            try:
                chamar_worker(ensaio, "simular" if args.simular else "capturar", meta["segundos"] + 90)
                chamar_worker(ensaio, "analisar", 600)
                r = json.loads((ensaio / "resultado.json").read_text())
                registro.update(estado="coletado", resultado=r)
                per = r["per_vs_log_tx"]
                print(f"  CRC válidos: {r['pacotes_crc_valido']}; PER/log TX: {per}; IQ preservado.", flush=True)
                if nome.startswith("checagem_") and r["pacotes_corretos_distintos"] == 0:
                    estado["pendencias"].append(f"{nome}: nenhum pacote correto; conferir captura antes da coleta longa.")
            except Exception as e:
                registro.update(estado="erro", erro=str(e))
                (ensaio / "erro.txt").write_text(traceback.format_exc())
                raise RuntimeError(f"Falha em {nome}; dados preservados em {ensaio}") from e
            finally:
                salvar_json(pasta / "sessao.json", estado)
            if indice == 3 and estado["pendencias"]:
                raise RuntimeError("Checagem inicial incompleta; a sequência longa foi interrompida para diagnóstico.")
            if indice == len(itens) and args.perfil == "completo" and not repeticoes_adicionadas:
                repeticoes_adicionadas = True
                candidatos = [e["resultado"] for e in estado["ensaios"] if e.get("resultado")
                              and e["id"].startswith("taxa_")]
                validos = [r for r in candidatos if r["per_vs_log_tx"] is not None
                           and r["per_vs_log_tx"] <= 0.01 and r["banda_99"]
                           and r["banda_99"]["largura_hz"] <= 1e6]
                if validos:
                    melhor = max(validos, key=lambda r: r["goodput_coleta_bps"])["configuracao"]
                    for rep in (1, 2):
                        itens.append((f"repeticao_melhor_{rep}", melhor["esquema"], melhor["pulso"],
                                      melhor["rb"], 60, melhor["ganho_rx"], False))
                else:
                    estado["pendencias"].append("Nenhuma taxa da triagem atingiu PER/log TX <=1% e banda estimada <=1 MHz.")
        estado["status"] = "coletado_com_pendencias" if estado["pendencias"] else "coletado"
    except KeyboardInterrupt:
        codigo_saida = 130
        estado["status"] = "interrompido"
        estado["erro"] = "Ctrl+C; resultados anteriores preservados"
    except Exception:
        codigo_saida = 1
        estado["status"] = "erro"
        estado["erro"] = traceback.format_exc()
        print(estado["erro"], file=sys.stderr)
    finally:
        estado["fim"] = agora()
        salvar_json(pasta / "sessao.json", estado)
        print("Calculando hashes e reunindo os resultados...", flush=True)
        pacote = empacotar(pasta)
        print(f"\nStatus: {estado['status']}\nResultados e IQ: {pasta}\nResumo sem IQ: {pacote}", flush=True)
        print("Suba a pasta completa usando Git LFS para sinal.cu8. Não descarte os arquivos que falharam.")
    return codigo_saida


if __name__ == "__main__":
    raise SystemExit(main())
