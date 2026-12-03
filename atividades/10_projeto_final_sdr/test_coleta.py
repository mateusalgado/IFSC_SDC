"""Verificações offline do coletor: python -m unittest -v test_coleta."""
import ast
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

import coletar_linux as coleta
from coleta_analise import analisar, salvar_json
from sdrlink import quadro
from sdrlink.modem import Config, modular
from sdrlink.receptor import receber


class ColetaTests(unittest.TestCase):
    def meta(self, **extra):
        return {"simulado": True, "esquema": "ook", "pulso": "ret", "fs_tx": 80000,
                "fs_rx": 80000, "rb": 10000, "desloc": 16000, "semente": 2026,
                "segundos": 2, **extra}

    def test_forma_referencia_igual_ao_codigo_original(self):
        fonte = coleta.RAIZ / "referencia_ook/pluto_tx_ook_v2.py"
        arvore = ast.parse(fonte.read_text())
        # Somente funções puras, sem executar a conexão/tx no topo do original.
        funcoes = ast.Module(body=[n for n in arvore.body if isinstance(n, ast.FunctionDef)], type_ignores=[])
        contexto = {"np": np, "PREAMBLE_BITS": "10"*8, "SYNC_BITS": "1111100110101", "GUARD_BITS": "0"*16}
        exec(compile(funcoes, str(fonte), "exec"), contexto)
        bits, _ = contexto["build_frame_bits"](coleta.MENSAGEM_REF.decode())
        for sps in (20, 200):
            esperado = contexto["build_ook_envelope"](bits, sps, 0.1)
            np.testing.assert_allclose(coleta.forma_referencia(sps), esperado, atol=3e-8)

    def test_sequencias_distintas_e_tamanho_real_dbpsk(self):
        for esquema, pulso in (("ook", "ret"), ("fsk", "gauss"), ("dbpsk", "rrc")):
            meta = self.meta(esquema=esquema, pulso=pulso, desloc=0)
            x, p1 = coleta.montar_lote(meta, 0)
            y, p2 = coleta.montar_lote(meta, len(p1), len(x))
            self.assertEqual(len(x), len(y))
            self.assertEqual(p2[0]["seq"], p1[-1]["seq"]+1)
            pacotes, _ = receber(np.concatenate((x, y, np.zeros(400))), 8, Config(esquema, pulso), meta["rb"])
            self.assertEqual([p.seq for p in pacotes], list(range(len(p1)+len(p2))))

    def test_crc_invalido_visivel_para_ber_sem_ser_aceito(self):
        dados = quadro.payload_prbs(3)
        bits = quadro.montar(3, dados)
        bits[29+24+20] ^= 1
        x = np.concatenate((np.zeros(80), modular(bits, 8, Config()), np.zeros(200)))
        diag = []
        pacotes, cont = receber(x, 8, Config(), 10000, candidatos=diag)
        self.assertEqual(pacotes, [])
        self.assertGreater(cont["crc_invalido"], 0)
        d = next(d for d in diag if d["seq"] == 3 and len(d["payload"]) == 128)
        self.assertFalse(d["crc_valido"])
        erros = np.unpackbits(np.frombuffer(d["payload"], np.uint8) ^ np.frombuffer(dados, np.uint8)).sum()
        self.assertEqual(erros, 1)

    def criar_captura(self, pasta, frames):
        meta = self.meta()
        salvar_json(pasta / "ensaio.json", meta)
        salvar_json(pasta / "captura.json", {"completa": True})
        salvar_json(pasta / "transmissao.json", {"completa": True})
        enviados = [{"seq": s, "payload_hex": quadro.payload_prbs(s).hex()} for s in range(3)]
        (pasta / "tx.jsonl").write_text(json.dumps({"evento": "buffer_aceito", "pacotes": enviados})+"\n")
        x = np.zeros(3*80000, complex)
        for inicio, seq, corromper in frames:
            bits = quadro.montar(seq, quadro.payload_prbs(seq))
            if corromper:
                bits[29+24+20] ^= 1
            y = modular(bits, 8, Config())
            x[inicio:inicio+len(y)] = y
        x *= 0.5*np.exp(2j*np.pi*16000/80000*np.arange(len(x)))
        iq = np.empty(2*len(x), np.uint8)
        iq[::2] = np.rint(127.5+127.5*x.real).astype(np.uint8)
        iq[1::2] = np.rint(127.5+127.5*x.imag).astype(np.uint8)
        iq.tofile(pasta / "sinal.cu8")

    def test_per_duplicatas_ber_e_quadro_cruzando_bloco(self):
        with tempfile.TemporaryDirectory() as d:
            pasta = Path(d)
            # Quadro 0 cruza o limite de 1 s; reaparece como duplicata.
            # Quadro 1 contém um erro de payload; quadro 2 não chega.
            self.criar_captura(pasta, [(78000, 0, False), (100000, 0, False), (125000, 1, True)])
            r = analisar(pasta)
            self.assertEqual(r["pacotes_corretos_distintos"], 1)
            self.assertEqual(r["duplicados_corretos"], 1)
            self.assertAlmostEqual(r["per_vs_log_tx"], 2/3)
            self.assertAlmostEqual(r["goodput_coleta_bps"], 1024/3)
            self.assertEqual(r["bits_errados"], 1)
            self.assertEqual(r["bits_comparados"], 2048)
            self.assertEqual(r["quadros_sem_candidato_associavel"], 1)

    def test_sem_recepcao_nao_vira_ber_zero(self):
        with tempfile.TemporaryDirectory() as d:
            pasta = Path(d)
            self.criar_captura(pasta, [])
            r = analisar(pasta)
            self.assertEqual(r["per_vs_log_tx"], 1)
            self.assertEqual(r["goodput_coleta_bps"], 0)
            self.assertIsNone(r["ber_condicional"])

    def test_falha_preserva_sessao_e_pacote(self):
        with tempfile.TemporaryDirectory() as d:
            argv = ["coletar_linux.py", "--simular", "--perfil", "rapido", "--saida", d]
            with patch("sys.argv", argv), patch.object(coleta, "chamar_worker", side_effect=RuntimeError("falha injetada")):
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(coleta.main(), 1)
            pasta = next(p for p in Path(d).iterdir() if p.is_dir())
            self.assertEqual(json.loads((pasta / "sessao.json").read_text())["status"], "erro")
            self.assertTrue((pasta / "manifesto_sha256.json").exists())
            self.assertTrue(list(Path(d).glob("*_resumo.zip")))

    def test_captura_assincrona_sinaliza_pronto_e_preserva_tamanho(self):
        class RtlFalso:
            gain = 29.7
            sample_rate = 80000
            cancelado = False
            fechado = False

            def read_bytes(self, n):
                return b""

            def read_bytes_async(self, callback, n):
                while not self.cancelado:
                    callback(bytes([128])*n, None)

            def cancel_read_async(self):
                self.cancelado = True

            def close(self):
                self.fechado = True

        class PipeFalso:
            def __init__(self):
                self.mensagens = []

            def send(self, valor):
                self.mensagens.append(valor)

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as d:
            pasta = Path(d)
            rtl, pipe = RtlFalso(), PipeFalso()
            with patch.object(coleta, "abrir_rtl", return_value=rtl):
                coleta.capturar(pasta, self.meta(), pipe)
            r = json.loads((pasta / "captura.json").read_text())
            self.assertEqual(pipe.mensagens, [{"pronto": True}])
            self.assertTrue(r["completa"])
            self.assertTrue(rtl.fechado)
            self.assertEqual((pasta / "sinal.cu8").stat().st_size, 10*80000*2)
            self.assertEqual(r["ganho_real_db"], 29.7)
            self.assertTrue((pasta / "blocos_rx.jsonl").stat().st_size)


if __name__ == "__main__":
    unittest.main()
