"""Análise em blocos das capturas do coletor; não abre dispositivos.

As métricas são de bancada. A BER inclui candidatos rejeitados pelo CRC,
condicionada à identificação de comprimento e sequência presentes no log TX.
Perdas de sincronismo/cabeçalho são informadas separadamente, nunca como BER=0.
"""
import csv
import json
from pathlib import Path

import numpy as np

from sdrlink import metricas, quadro
from sdrlink.modem import Config, amostras_do_quadro
from sdrlink.receptor import cu8_para_complexo, preparar, receber


def salvar_json(path, value):
    path = Path(path)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
    tmp.replace(path)


def analisar(pasta):
    pasta = Path(pasta)
    meta = json.loads((pasta / "ensaio.json").read_text())
    captura = json.loads((pasta / "captura.json").read_text())
    enviados = {}
    for line in (pasta / "tx.jsonl").read_text().splitlines():
        e = json.loads(line)
        if e["evento"] == "buffer_aceito":
            enviados.update({p["seq"]: bytes.fromhex(p["payload_hex"]) for p in e["pacotes"]})
    cfg = Config(meta["esquema"], meta["pulso"])
    fs, rb, desloc = meta["fs_rx"], meta["rb"], meta["desloc"]
    bruto = np.memmap(pasta / "sinal.cu8", dtype=np.uint8, mode="r")
    n = len(bruto) // 2
    if n == 0 or len(bruto) % 2:
        raise ValueError("Captura IQ vazia ou com número ímpar de bytes")
    sps = 8
    # Suporta também falsos cabeçalhos de 255 bytes. O prefixo protege a
    # reamostragem; os inícios no overlap são descartados, sem perder quadros.
    margem = int(np.ceil(fs * ((quadro.bits_do_quadro(255) + 2 * cfg.span + 4) / rb + 0.01)))
    passo = int(fs)  # ~1 s: memória limitada mesmo em taxas altas
    corretos, aceitos, candidatos, offsets = set(), [], {}, []
    erros_aceitos = duplicados = desconhecidos = saturadas = candidatos_totais = 0
    referencia = meta.get("referencia", False)
    f, ruido = metricas.psd(cu8_para_complexo(np.asarray(bruto[:int(fs) ])), fs, 16384)
    # 0,5 s inicial, antes de qualquer envio; o coletor espera 1 s após READY.
    psd_soma, psd_n = np.zeros_like(ruido), 0
    with (pasta / "candidatos.csv").open("w", newline="") as out:
        w = csv.writer(out)
        w.writerow(["tempo_s", "seq", "crc_valido", "rho", "payload_hex", "associavel_ao_log_tx"])
        for c0 in range(0, n, passo):
            c1 = min(c0 + passo, n)
            a, b = max(0, c0 - margem), min(n, c1 + margem)
            x = cu8_para_complexo(np.asarray(bruto[2*a:2*b]))
            x -= x.mean()
            y = preparar(x, fs, rb, sps, desloc, n0=a)
            diag = []
            pacotes, _ = receber(y, sps, cfg, rb,
                                  formato="referencia" if referencia else "projeto", candidatos=diag)
            for p in pacotes:
                instante = a / fs + p.tempo_s
                if not c0 / fs <= instante < c1 / fs:
                    continue
                p.tempo_s = instante
                aceitos.append(p)
                offsets.append(p.offset_hz)
                if referencia:
                    continue
                if p.seq not in enviados:
                    desconhecidos += 1
                elif p.payload != enviados[p.seq]:
                    erros_aceitos += 1
                elif p.seq in corretos:
                    duplicados += 1
                else:
                    corretos.add(p.seq)
            for d in diag:
                instante = a / fs + d["tempo_s"]
                if not c0 / fs <= instante < c1 / fs:
                    continue
                candidatos_totais += 1
                seq = d["seq"]
                associavel = seq in enviados and len(d["payload"]) == len(enviados[seq])
                w.writerow([instante, seq, int(d["crc_valido"]), d["rho"], d["payload"].hex(), int(associavel)])
                # Um candidato por sequência: preferência por CRC válido,
                # depois maior correlação. A política fica registrada abaixo.
                prioridade = (d["crc_valido"], d["rho"])
                if associavel and (seq not in candidatos or prioridade > candidatos[seq][0]):
                    candidatos[seq] = (prioridade, d["payload"])
            centro = np.asarray(bruto[2*c0:2*c1])
            saturadas += int(np.count_nonzero((centro == 0) | (centro == 255)))
            if c0 >= fs and len(centro) >= 2 * 16384:
                _, pxx = metricas.psd(cu8_para_complexo(centro), fs, 16384)
                psd_soma += pxx
                psd_n += 1
    with (pasta / "pacotes.csv").open("w", newline="") as out:
        w = csv.writer(out)
        w.writerow(["seq", "tempo_s", "offset_hz", "rho", "payload_hex"])
        for p in aceitos:
            w.writerow([p.seq, p.tempo_s, p.offset_hz, p.rho, p.payload.hex()])
    bits_errados = bits_comparados = 0
    for seq, (_, payload) in candidatos.items():
        a = np.frombuffer(payload, dtype=np.uint8)
        b = np.frombuffer(enviados[seq], dtype=np.uint8)
        bits_errados += int(np.unpackbits(a ^ b).sum())
        bits_comparados += 8 * len(payload)
    banda = None
    if psd_n:
        medida = psd_soma / psd_n
        sinal = np.maximum(medida - ruido, 0)
        np.savez_compressed(pasta / "espectro.npz", f_hz=f, psd_rx=medida, psd_ruido=ruido,
                            psd_subtraida=sinal)
        if sinal.sum() > 0:
            acum = np.cumsum(sinal) / sinal.sum()
            lo, hi = np.searchsorted(acum, [0.005, 0.995])
            banda = {"largura_hz": float(f[hi] - f[lo]), "inferior_hz": float(f[lo]),
                     "superior_hz": float(f[hi]),
                     "metodo": "Welch em toda a banda RX; subtração da PSD dos 0,5 s sem TX; negativos zerados",
                     "limite": "Estimativa inclui interferentes e incerteza da subtração de ruído; revisar espectro."}
    duracao = n / fs
    conclusao = json.loads((pasta / "transmissao.json").read_text())
    completo = captura["completa"] and conclusao["completa"]
    r = {"simulado": meta["simulado"], "escopo": "bancada em um computador, não prova oficial",
         "completo": completo, "duracao_captura_s": duracao,
         "duracao_tx_nominal_s": meta["segundos"], "configuracao": meta,
         "buffers_tx_sem_confirmacao_rf": True,
         "politica_tx": "Enviados = buffers aceitos pela API TX, sem confirmação de emissão física/underrun.",
         "quadros_log_tx": len(enviados), "pacotes_crc_valido": len(aceitos),
         "pacotes_corretos_distintos": len(corretos) if not referencia else None,
         "duplicados_corretos": duplicados, "aceitos_conteudo_errado": erros_aceitos,
         "aceitos_sequencia_desconhecida": desconhecidos,
         "per_vs_log_tx": (1 - len(corretos) / len(enviados)) if enviados and not referencia and completo else None,
         "goodput_coleta_bps": sum(8 * len(enviados[s]) for s in corretos) / duracao
                                if not referencia and completo else None,
         "denominador_goodput": "Duração total da captura, incluindo esperas e intervalos ociosos; exclui duplicatas.",
         "ber_condicional": bits_errados / bits_comparados if bits_comparados else None,
         "bits_errados": bits_errados, "bits_comparados": bits_comparados,
         "candidatos_comparados": len(candidatos), "candidatos_totais": candidatos_totais,
         "quadros_sem_candidato_associavel": len(enviados) - len(candidatos) if not referencia else None,
         "politica_ber": "Antes do CRC; somente comprimento/seq presentes no log TX. Um candidato por seq, "
                         "preferindo CRC válido, depois maior correlação. Cabeçalhos falsos podem enviesar. "
                         "Sem candidato não significa zero erros: perdas entram na PER. Não é BER incondicional.",
         "fracao_amostras_saturadas": saturadas / (2*n), "banda_99": banda,
         "offset_hz": {"media": float(np.mean(offsets)), "desvio": float(np.std(offsets))} if offsets else None}
    if referencia:
        r["nota_referencia"] = "Quadro original repetido, sem sequência; somente contagens e espectro, sem goodput único/PER."
    salvar_json(pasta / "resultado.json", r)
    return r
