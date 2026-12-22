# O que mudou — branch `melhorias/estabilidade`

Implementação do plano de melhorias e, depois, dos itens de segurança abaixo.

## Segurança

- **Kill:** o SIGTERM vai só para o processo exato que estava na tela (`pidfd` + horário de início), nunca para outro
  que tenha reaproveitado o PID. Sessões dentro de um daemon compartilhado não podem ser encerradas isoladamente.
- **XSS:** nenhum `onclick` inline; os dados vão em `data-arg` escapado, com um único listener.
- **Chart.js 4.4.7** embutido no pacote (conferido com o hash do npm). O dashboard não carrega nada de fora.
- **HTTP:** CSP que só aceita os scripts da própria página, validação de `Host` e limite de 15 s por conexão parada.
  IPs, `localhost` e o nome da máquina funcionam direto; outros nomes entram em `[web].allowed_hosts`.
- **Por decisão do dono:** sem senha e escutando em `0.0.0.0`, pois roda só na máquina ou VM dele.

## Travamentos

- **TUI:** coleta, gravação e leitura de conversas saíram da thread da interface. Se um tick demora, o próximo é pulado.
- **Banco (`db.py`):** tempo de espera de 250 ms (5 s no serviço), transações curtas, só grava o que mudou.
  Falha vira log e nova tentativa, não exceção. Schema versionado por `PRAGMA user_version`.
- **Escritor único (`writer_lock.py`, `recorder.py`):** só um processo grava por vez; os outros apenas exibem.
- **Backfill:** lê sem transação aberta e grava em lotes de 200. Repetir leva menos de 1 s.
- **Bancos de terceiros:** leitura com cache e espera de 250 ms; em falha, usa o último dado bom.
- **Serviço:** nenhum erro encerra a coleta. `/healthz`, faixa "Collector stopped" e watchdog do systemd.
- **Dashboard:** uma atualização por vez, com limite de 10 s, e nenhuma com a aba oculta.

## Dados corrigidos

- **Tokens do Claude:** o mesmo `usage` era somado em cada linha da resposta (~1,5x na amostra medida).
- **OpenCode:** cada linha é uma sessão; antes, um processo recebia a soma de todas.
- **Codex:** cache deixou de contar duas vezes; o processo nunca é ligado a uma thread de outro diretório.
- **CPU e memória** são medidos de verdade.
- **Processos sem id de sessão** aparecem enquanto vivos e não viram histórico.
- **Custo:** preços por modelo das páginas oficiais (21/12/2026), com escrita e leitura de cache separadas.
  Modelo sem preço conhecido aparece sem custo, em vez de receber um preço padrão.
- **Contexto:** modelos atuais usam janela de 1M; antes o percentual saía até 5x maior.

## Bugs encontrados durante o trabalho (não estavam no plano)

- O backfill do agy **sempre** falhava em silêncio, por causa do formato da data.
- Nome ou prompt com texto como `[/x]` derrubava a TUI.
- Ao abrir a TUI, o campo de busca oculto ficava com o foco e os atalhos não respondiam.
- O nome da conta Codex não aparecia no painel de cotas da TUI.
- A linha do tempo do dashboard não mostrava as 3 horas mais recentes.

## Novidades

Alertas (desligados por padrão), custo por dia, busca e filtro no histórico inteiro, colunas CPU/MEM,
detalhes e conversa no histórico da TUI, `config.toml`, `--backfill --refresh`, `--cleanup`, testes e CI.

## Onde me afastei do plano

- **Limpeza do histórico** é o comando `--cleanup`, com backup verificado, e não uma migração automática.
- **`--refresh`** altera só os campos que a fonte fornece e não mexe nas datas.
- **Tokens** aceitam correção para baixo (antes valia sempre o maior valor); zero nunca apaga um valor existente.
- **Cache do Claude** usa o preço de 1 hora, o único tipo visto nos registros reais.
- **Haiku 5.5** muda de preço acima de 100 mil tokens por requisição; a estimativa usa a faixa menor.
- **2-E (caminho do JSONL)** não se confirmou; ficou só a busca reserva pelo id da sessão.
- **2-H (Codex)** só vale quando o próprio processo mantém o rollout aberto. Nas sessões atuais quem o mantém é o
  daemon, então vale a escolha por diretório e horário, que pode errar com duas sessões no mesmo diretório.
- **Filtro por projeto e data** no histórico: a API aceita texto (`q`) e datas (`from`, `to`), mas a tela só tem a
  busca, que já cobre o caminho do projeto.

## Limitação conhecida

Sessões Codex vindas só do backfill têm apenas o total de tokens, sem divisão entre entrada, saída e cache.
Por isso aparecem com custo zero, e o custo por projeto e por dia fica subestimado (já era assim antes).

## Ativação no banco real (ainda não feita)

Ensaiada numa cópia: 119 MB → 56 MB e total de tokens do OpenCode idêntico ao da fonte.
A limpeza remove cerca de 1.300 linhas: Claude ~797, Codex ~371, OpenCode ~120, agy ~16.

```bash
# feche as TUIs abertas
systemctl --user stop vcagentmon
cp ~/.local/share/agent-top/history.db ~/.local/share/agent-top/history.db.antes
cd ~/projects/agent-top && git merge melhorias/estabilidade
uv tool install --editable . --force      # troca psutil por rich nas dependências
vcagentmon --cleanup
vcagentmon --backfill --refresh
systemctl --user start vcagentmon
curl -s http://127.0.0.1:8765/healthz
```

Para voltar atrás: parar o serviço, restaurar `history.db.antes` (apagando `history.db-wal` e `history.db-shm`)
e voltar o código para `5f5a48b`.
