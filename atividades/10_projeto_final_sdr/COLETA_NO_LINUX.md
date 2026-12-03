# Coleta automática do projeto final no Linux

Preparado em 02/12/2026 para ADALM-Pluto como transmissor e RTL-SDR como receptor,
conectados ao mesmo PC. Copie os blocos **bash** abaixo, na ordem. O Python
coordena os dois rádios; não é necessário abrir dois terminais.

O coletor foi verificado sem hardware: 21 ensaios sintéticos e 7 testes de perdas,
duplicatas, CRC inválido, fronteiras de processamento e preservação após erro.
A comunicação USB/RF ainda precisa ser validada no seu Linux.

## 1. Levar os arquivos novos

Leve `kit_coleta_linux.zip` e extraia seu conteúdo **na raiz do repositório SDC**
do outro PC. O ZIP contém os scripts novos, o receptor atualizado, testes,
referência e este documento, dentro de `atividades/10_projeto_final_sdr/`.
O ambiente Python do Mac não está no pacote e não deve ser copiado.

Os arquivos estão na branch `codex/coleta-sdr-linux`. Se você baixar essa branch,
não precisa extrair o ZIP. Se ainda não tem o repositório no Linux, clone-o com:

```bash
git clone --branch codex/coleta-sdr-linux https://github.com/mateusalgado/IFSC_SDC.git
cd IFSC_SDC
```

Se já tem o repositório, abra um terminal dentro dele e execute:

```bash
git fetch origin
git switch codex/coleta-sdr-linux
git pull --ff-only
```

Não substitua arquivos se o outro PC tiver alterações próprias ainda não salvas.
O ZIP continua disponível como alternativa de transferência sem Git.

## 2. Instalar dependências no Ubuntu ou Fedora

Este bloco serve para Ubuntu e Fedora tradicional com `dnf`. Em Fedora Atomic
(Silverblue/Kinoite), use um ambiente de desenvolvimento/toolbox com acesso USB;
o bloco não altera a imagem imutável do sistema.

```bash
(
  set -euo pipefail
  if command -v apt-get >/dev/null 2>&1; then
    sudo apt-get update
    sudo apt-get install -y python3 python3-venv python3-pip \
      libiio-utils libad9361-0 rtl-sdr usbutils git-lfs unzip
  elif command -v dnf >/dev/null 2>&1; then
    sudo dnf install -y python3 python3-pip \
      libiio libiio-utils libad9361-iio rtl-sdr usbutils git-lfs unzip
  else
    echo 'Sistema não reconhecido; pare e envie a saída deste terminal.'
    exit 1
  fi
)
```

Se a instalação falhar, pare neste ponto e guarde a mensagem. Não é necessário
reinstalar ou atualizar o firmware dos rádios.

Abra um terminal **dentro do repositório** e execute:

```bash
cd "$(git rev-parse --show-toplevel)/atividades/10_projeto_final_sdr"
python3 -m venv .venv
source .venv/bin/activate
python -m pip install numpy scipy 'pyadi-iio==0.0.21' 'pylibiio==0.25' 'pyrtlsdr==0.5.1'
python -c "import numpy, scipy, adi, iio; from rtlsdr import RtlSdr; print('Bibliotecas OK; libiio:', iio.version)"
```

As versões pyadi-iio/pylibiio acima correspondem ao ambiente usado no projeto
e à libiio nativa 0.x. A biblioteca nativa vem dos pacotes do Linux, não do pip.

## 3. Verificar o coletor sem transmitir

```bash
python -m unittest -v test_coleta
python coletar_linux.py --simular --perfil completo --saida /tmp/sdc_teste_coletor
```

O primeiro comando deve terminar com `OK`. O segundo deve terminar com
`Status: coletado`, após 21 ensaios sintéticos. Não abre os rádios. Os resultados
ficam identificados como `SIMULADO_...` e **não são evidência de recepção real**.

## 4. Conectar e preparar a bancada

1. Conecte o Pluto à porta USB de dados e conecte o RTL-SDR a outra porta USB.
2. Coloque as antenas e mantenha a montagem fixa durante toda a sessão.
3. Meça a distância entre antenas. Anote antenas, orientação, obstáculos e local.
4. Tire uma foto da montagem para incluir nos resultados.
5. Feche SDR++, GQRX, outros scripts e qualquer programa usando os rádios.
6. Reserve cerca de **10 GB livres**. O conjunto de IQ pode ocupar aproximadamente
   4 GB; o Git LFS mantém uma cópia local adicional ao preparar o upload.

O comando padrão usa as configurações existentes do projeto: frequência central
915 MHz, deslocamento de 200 kHz e ganho TX de -20 dB. Use-as somente se forem as
condições autorizadas para sua bancada. Para outra frequência autorizada,
acrescente `--freq VALOR_EM_HZ`. Não é necessário aumentar a potência.

O coletor aguarda 10 minutos para aquecer o RTL-SDR e recalibra a partir de
86 ppm. O valor final é medido; não fica fixado em 86.

## 5. Rodar a coleta completa com um comando

Copie o bloco inteiro. Ele pede a descrição da montagem e depois inicia.
Use uma descrição real, por exemplo: `2 m; antenas verticais originais; sala;
visada direta; dispositivos na mesma mesa`.

```bash
read -r -p 'Descreva distância, antenas, orientação e local: ' SDC_NOTA
python coletar_linux.py --executar --perfil completo --nota "$SDC_NOTA"
```

Planeje **30 a 60 minutos**, dependendo do processamento do PC. Durante o
aquecimento ou análises longas, o terminal informa o caminho do log em andamento.
Não suspenda o computador, remova dispositivos ou mova as antenas no meio da sessão.

O programa executa:

| Ordem | Coleta |
|---|---|
| 1 | Aquecimento e calibração com tom do Pluto; teste liga/desliga para rejeitar interferente |
| 2 | Checagem de 5 s de OOK, 2-FSK e DBPSK; sem recepção correta, para antes dos ensaios longos |
| 3 | Reprodução da forma de onda OOK original, 60 s |
| 4 | OOK retangular/rampa, 2-FSK retangular/gaussiana e DBPSK retangular/RRC, 60 s cada a 10 kbit/s |
| 5 | 2-FSK gaussiana e DBPSK RRC a 20, 50 e 100 kbit/s, 15 s por configuração |
| 6 | DBPSK a 20 kbit/s com três ganhos RX, 20 s cada |
| 7 | Duas repetições de 60 s da melhor configuração da triagem, se houver candidata com PER/log TX ≤1% e banda estimada ≤1 MHz |
| 8 | Manifesto SHA-256 e ZIP pequeno com resultados e logs, sem IQ |

O TX do projeto usa buffers **não cíclicos** e sequências distintas. A recepção
grava IQ em outro processo, e a análise acontece depois de parar o TX. A
referência original, que não possui sequência, é registrada separadamente.

Se terminar com `coletado_com_pendencias`, os dados são úteis, mas ainda existe
uma condição não atendida, registrada em `sessao.json`. `coletado` significa
que a coleta terminou; não certifica aprovação do projeto ou da competição.

Se quiser testar somente a conexão primeiro, este comando faz calibração e as
três checagens curtas, em uma pasta separada:

```bash
read -r -p 'Descrição da montagem: ' SDC_NOTA
python coletar_linux.py --executar --perfil rapido --nota "$SDC_NOTA"
```

Depois, com o receptor já aquecido, a coleta completa pode usar
`--aquecimento 0`. A calibração continua sendo executada. **Não desligue o dongle
entre essas duas sessões** se for pular o aquecimento.

## 6. Se houver erro

Não apague a pasta. Mesmo uma falha inicial gera `sessao.json`, logs e um
`*_resumo.zip`. As capturas que já foram gravadas também são preservadas.

- **Pluto não encontrado:** confirme a porta USB de dados. O padrão faz descoberta
  pelo pyadi-iio. Se você sabe o endereço do seu Pluto, repita com, por exemplo,
  `--uri ip:192.168.2.1`. O IP antigo de um script do professor era `192.168.2.22`;
  ele não deve ser assumido para este aparelho.
- **RTL ocupado/sem permissão:** feche os programas de rádio e envie a mensagem
  completa. O coletor não altera permissões nem remove drivers do kernel.
- **Nenhum pacote correto:** a captura foi guardada. Envie-a junto dos logs;
  não faça todas as combinações manualmente nem aumente a potência para tentar
  esconder o problema.
- **Timeout:** o processo do ensaio é interrompido e os resultados anteriores
  ficam disponíveis. Se o processo de hardware travar e for encerrado à força,
  desconecte o Pluto antes de recomeçar para garantir que o tom de calibração parou.

Para registrar a identificação USB em caso de dificuldade:

```bash
lsusb
iio_info -s
```

Para parar voluntariamente, pressione **Ctrl+C uma vez** e espere o salvamento
dos resultados. Evite fechar o terminal durante essa etapa.

## 7. Conferir e acrescentar as fotos

O terminal mostra o caminho exato, no formato:

```text
atividades/10_projeto_final_sdr/coletas/COLETA_YYYYMMDD_HHMMSS_XXXXXX/
```

Conteúdo principal:

| Arquivo/pasta | Conteúdo |
|---|---|
| `sessao.json` | Status, montagem, lista de ensaios e pendências |
| `calibracao.json` | Correção ppm e offset residual |
| `ambiente.json` | Sistema e versões das bibliotecas |
| `codigo/` e `codigo_sha256.json` | Cópia exata dos scripts utilizados e hashes |
| `ensaios/*/ensaio.json` | Modulação, pulso, taxas, frequência, ganho e duração |
| `ensaios/*/sinal.cu8` | Captura IQ completa para reprocessamento |
| `ensaios/*/captura.json` | Tamanho, integridade da captura e ganho real RX |
| `ensaios/*/tx.jsonl` | Tentativas, buffers aceitos pela API e payloads enviados |
| `ensaios/*/pacotes.csv` | Pacotes aceitos pelo CRC |
| `ensaios/*/candidatos.csv` | Inclui payloads rejeitados pelo CRC, para investigar BER |
| `ensaios/*/resultado.json` | Métricas, políticas de contagem e limitações |
| `ensaios/*/espectro.npz` | PSD do sinal e do ruído de fundo |
| `manifesto_sha256.json` | Tamanho e hash dos arquivos produzidos pelo coletor |

Copie as fotos para uma subpasta `fotos/` dentro da sessão correspondente. Fotos
adicionadas depois do término não estarão no manifesto automático; isso é esperado.

## 8. Subir os resultados no GitHub

Faça o upload na branch de coleta. **As capturas precisam de Git LFS**: cada
ensaio longo produz um arquivo de centenas de MB e o repositório já ignora
`*.cu8`. O bloco abaixo configura LFS e adiciona esses arquivos explicitamente.
Só inclui as sessões reais `COLETA_*`, não os testes sintéticos.

No terminal que está dentro do projeto, copie:

```bash
(
  set -euo pipefail
  cd "$(git rev-parse --show-toplevel)"
  git switch -c "codex/coleta-sdr-$(date +%Y%m%d-%H%M%S)"
  git lfs install --local
  git lfs track 'atividades/10_projeto_final_sdr/coletas/**/sinal.cu8'

  git add .gitattributes
  git add atividades/10_projeto_final_sdr/coletar_linux.py \
    atividades/10_projeto_final_sdr/coleta_analise.py \
    atividades/10_projeto_final_sdr/test_coleta.py \
    atividades/10_projeto_final_sdr/COLETA_NO_LINUX.md \
    atividades/10_projeto_final_sdr/README.md \
    atividades/10_projeto_final_sdr/registro_ia.md \
    atividades/10_projeto_final_sdr/sdrlink/receptor.py

  find atividades/10_projeto_final_sdr/coletas -maxdepth 1 -type d \
    -name 'COLETA_*' -print0 | while IFS= read -r -d '' SDC_SESSAO; do
      git add "$SDC_SESSAO"
      find "$SDC_SESSAO" -type f -name 'sinal.cu8' -print0 |
        xargs -0 -r git add -f --
    done

  git lfs ls-files
  git diff --cached --stat
)
```

Confira a lista. `git lfs ls-files` deve mostrar as capturas `sinal.cu8` existentes.
Se havia outros arquivos já preparados para commit, eles também aparecem no
resumo; não inclua alterações alheias sem revisar. Depois faça o commit e push:

```bash
git commit -m "Registra coleta de bancada Pluto e RTL-SDR"
git push -u origin HEAD
git branch --show-current
git rev-parse HEAD
```

Se o upload LFS for recusado por limite de armazenamento/tráfego, não remova os
IQ. Envie primeiro o `*_resumo.zip` aqui e mantenha as capturas para uma
transferência separada. A ausência de IQ limita o reprocessamento posterior.

Volte a este chat com **o nome da branch e o hash do commit** e diga se o push
dos objetos LFS terminou. Eu poderei buscar essa revisão, conferir o manifesto,
reprocessar os sinais e usar os resultados reais no relatório.

## 9. O que ainda exige ação humana

- Mudar a distância ou as antenas. Para outra posição, repita o comando com uma
  nova descrição; cada execução cria sua própria pasta. Use `--aquecimento 0`
  somente se o dongle continuou ligado e aquecido.
- A prova oficial exige dois computadores, payloads do avaliador e condições
  padronizadas. Esta coleta em um computador é evidência de bancada.
- A apresentação e a defesa individual continuam sendo feitas pela equipe.

## Interpretação das métricas

O goodput usa somente payloads corretos distintos, dividido por toda a duração
da captura, incluindo esperas e intervalos. A PER compara com os buffers
aceitos pela API do transmissor. A API não confirma emissão física nem informa
todos os possíveis underruns; por isso os valores são identificados como
**PER/log TX de bancada**, não como certificação da prova.

A BER é calculada também antes do descarte pelo CRC, mas só em candidatos cujo
comprimento e sequência podem ser associados ao log TX. Cabeçalhos corrompidos,
ausência de sincronismo e falsos candidatos são limitações explícitas; quadros
sem candidato não são tratados como zero erros. O IQ permite revisar essa análise.

A banda de 99% é estimada pela PSD com subtração do ruído capturado antes de
ligar o TX. Interferentes e a incerteza da subtração ainda precisam de revisão.
O resultado da OOK original repetida fica separado, sem goodput único ou PER
por sequência, pois o protocolo original não tem esse campo.

## Referências das dependências

- [pyadi-iio: instalação e libiio nativa](https://github.com/analogdevicesinc/pyadi-iio/blob/main/doc/source/guides/quick.rst)
- [pyadi-iio: buffers de transmissão](https://analogdevicesinc.github.io/pyadi-iio/buffers/index.html)
- [Ubuntu: libad9361-0 e dependência libiio](https://packages.ubuntu.com/en/noble/libad9361-0)
- [Fedora: libiio](https://packages.fedoraproject.org/pkgs/libiio/libiio/)
- [Fedora: libad9361-iio](https://packages.fedoraproject.org/pkgs/libad9361-iio/libad9361-iio/)
- [GitHub: configurar Git LFS](https://docs.github.com/en/repositories/working-with-files/managing-large-files/configuring-git-large-file-storage)
