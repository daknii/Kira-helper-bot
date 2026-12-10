# Guia de Configuração — Kira Helper Bot

Passo a passo completo para configurar e operar o bot no servidor.

---

## 1. Subir ou reiniciar o bot

Sempre que houver atualização de comandos ou do banco, reinicie o bot para executar migrações automáticas (com backup pré-migração verificado) e sincronizar os Slash Commands:

```powershell
.\venv\Scripts\Activate.ps1
python main.py
```

### Pré-requisitos no Discord
- **Discord Developer Portal → Bot → Privileged Gateway Intents:** ative **ambos**:
  - **SERVER MEMBERS INTENT** (eventos de entrada/saída e leitura de membros/cargos).
  - **MESSAGE CONTENT INTENT** (obrigatório para o filtro anti-convite do `/automod` e detecção de conteúdo de mensagens).
- **Hierarquia de Cargos no servidor:** arraste o cargo do bot para **acima** dos cargos dos membros comuns e dos cargos de divisão (`Aprendiz`, `Samurai`) para que `/timeout`, `/kick`, `/ban`, testes de divisão e tickets funcionem corretamente.

### Variáveis de ambiente opcionais (`.env`)
- `DISCORD_TOKEN` *(obrigatório)* — token do bot.
- `SYNC_COMMANDS_ON_STARTUP` *(opcional, padrão `true`)* — define se o bot sincroniza Slash Commands ao iniciar (aceita `true`/`1`/`yes`/`on` ou `false`/`0`/`no`/`off`; valores não reconhecidos registram aviso no log e pulam o sync sem fallback global).
  - **Atenção:** o próprio `/sync` é um Slash Command. Se `SYNC_COMMANDS_ON_STARTUP=false` for ativado antes de o bot registrar os comandos no Discord ao menos uma vez, `/sync` não aparecerá no Discord até que seja feito um boot com `SYNC_COMMANDS_ON_STARTUP=true`.
- `SYNC_GUILD_ID` *(opcional)* — ID numérico de um servidor para sincronização instantânea durante desenvolvimento. Se preenchido com um valor inválido, o sync é **ignorado com aviso no log** (nunca faz fallback global acidental).

---

## 2. Configurar canais e cargos da staff (`/configurar`)

Em qualquer canal (restrito a **Administradores**), execute `/configurar`:

| Parâmetro | Tipo | Para que serve |
| :--- | :--- | :--- |
| `canal_logs` | Canal de texto | Logs detalhados de moderação, automod, badges, testes de divisão e transcripts `.txt` de tickets (`#logs`) |
| `categoria_tickets` | Categoria | Categoria onde os canais privados `ticket-usuario` e `teste-*` são criados |
| `cargo_staff_1` | Cargo | Adiciona um cargo de staff (ex: alto-escalão) |
| `cargo_staff_2` | Cargo | Adiciona outro cargo de staff (opcional) |
| `cargo_staff_3` | Cargo | Adiciona outro cargo de staff (opcional) |
| `canal_entrada` | Canal de texto | Mensagens automáticas de boas-vindas |
| `canal_saida` | Canal de texto | Avisos discretos de saída |
| `canal_punicoes` | Canal de texto | Mural público de punições |
| `canal_armadilha` | Canal de texto | Canal armadilha anti-spam: quem enviar mensagem lá é banido automaticamente |
| `canal_levelup` | Canal de texto | Avisos automáticos quando membros sobem de nível no sistema de XP |

- Todos os campos são **opcionais**: preencher um campo atualiza só aquele campo.
- `cargo_staff_1`, `cargo_staff_2` e `cargo_staff_3` **somam** cargos à lista. Para remover, use `/remove-staff`.
- O cargo `@everyone` é recusado.
- Rodar `/configurar` **sem parâmetros** exibe toda a configuração salva.

### Gerenciar múltiplos cargos de staff
- `/add-staff cargo:@Cargo` — adiciona um cargo à lista `staff_role_ids` (sem limite de 3 cargos).
- `/remove-staff cargo:@Cargo` — remove um cargo da lista `staff_role_ids`.

### Política de permissões de staff
- **Comandos administrativos** (`/configurar`, `/configurar-patentes`, `/add-staff`, `/remove-staff`, `/setup-regras`, `/setup-tickets`, `/setup-divisoes`, `/setup-armadilha`, `/desativar-armadilha`, `/embed`, `/automod`, `/resetar-xp`): exigem **Administrador**.
- **Comandos exclusivos do dono da aplicação** (`/backup-db`, `/sync`): exigem ser o dono do bot no Discord.
- **Ações de staff do bot** (`/dar-xp`, `/remover-xp`, `/dar-badge`, `/remover-badge` e avaliação `aprovar`/`reprovar` em testes de divisão): exigem **Administrador** ou possuir um dos **cargos configurados em `staff_role_ids`**.
- **Comandos de moderação** (`/warn`, `/warns`, `/unwarn`, `/timeout`, `/kick`, `/ban`, `/clear`, `/lock`, `/unlock`): aceitam **Administrador**, a **permissão nativa do Discord** correspondente ao comando ou um dos **cargos configurados em `staff_role_ids`**.
- **Fechar ticket**: permitido para quem abriu o ticket, **Administrador**, quem tem **Gerenciar Canais** ou qualquer cargo em `staff_role_ids`.
- **Imunidade a AutoMod e Canal Armadilha**: dono do servidor, **Administradores**, bots e cargos em `staff_role_ids`.

---

## 3. Publicar os painéis fixos

1. **Canal de Regras:**
   ```text
   /setup-regras canal_tickets:#seu-canal-de-tickets
   ```
   Publica o embed oficial com as 11 regras do servidor já mencionando o canal de tickets na regra 11.

2. **Canal de Tickets:**
   ```text
   /setup-tickets
   ```
   Publica o painel de suporte com o botão persistente **abrir ticket** (continua ativo após reiniciar o bot).

3. **Canal de Testes de Divisão:**
   ```text
   /setup-divisoes cargo_recrutados:@Recrutados cargo_aprendiz:@Aprendiz cargo_samurai:@Samurai
   ```
   Salva os cargos das divisões e publica o painel com os botões persistentes **teste · aprendiz** (exige `Recrutados`) e **teste · samurai** (exige `Aprendiz`).
   - Ao clicar, o bot cria um canal privado na categoria `categoria_tickets`.
   - Dentro do canal, a staff tem os botões **aprovar**, **reprovar** e **fechar ticket**:
     - **aprovar**: atribui automaticamente o novo cargo (`Aprendiz` ou `Samurai`), mantendo `Recrutados` (e removendo `Aprendiz` ao subir para `Samurai`), e registra em `canal_logs`.
     - **reprovar**: informa o resultado no canal sem alterar cargos e registra em `canal_logs`.
     - **fechar ticket**: gera transcript `.txt` no `canal_logs` e deleta o canal após 5s.

4. **Canal Armadilha (anti-spam, opcional):**
   ```text
   /setup-armadilha
   ```
   Salva o canal atual como `canal_armadilha` e publica o aviso. Membros comuns que enviarem mensagem ali (ou em threads dentro dele) são banidos automaticamente com exclusão das mensagens das últimas 24h e registro em `canal_logs` e `canal_punicoes`. Para desligar, use `/desativar-armadilha`.

5. **Embeds personalizados (opcional):**
   ```text
   /embed
   ```
   Abre um formulário para enviar comunicados com título, descrição, cor hex opcional (padrão `#2B2D31`), URL de imagem opcional e footer opcional (padrão: nome do servidor).

---

## 4. Comandos de Moderação e AutoMod

### Moderação
- `/warn <membro> <motivo> [membro_2..membro_5]` — registra advertência no SQLite para até 5 membros simultaneamente, tenta avisar na DM, responde em privado e registra em `canal_punicoes` e `canal_logs`. Se o escalonamento estiver ativo no `/automod`, atingir 3 warns aplica ban automático.
- `/warns <membro>` — lista as advertências do membro (mostra as 10 mais recentes).
- `/unwarn <id_warn>` — remove uma advertência pelo ID e registra em `canal_logs`.
- `/timeout <membro> <minutos> [motivo]` — aplica castigo nativo (1 a 40320 min) e registra em `canal_logs` e `canal_punicoes`.
- `/kick <membro> [motivo] [membro_2..membro_5]` — expulsa até 5 membros respeitando hierarquia de cargos.
- `/ban <membro> [motivo] [deletar_mensagens_dias] [membro_2..membro_5]` — bane até 5 membros respeitando hierarquia (0 a 7 dias de histórico).
- `/clear <quantidade>` — apaga de 1 a 100 mensagens do canal atual com log.
- `/lock [canal] [motivo]` — impede `@everyone` de enviar mensagens no canal e registra em `canal_logs`.
- `/unlock [canal]` — restaura o envio de mensagens para `@everyone` e registra em `canal_logs`.

### AutoMod (`/automod`, restrito a Administradores)
- `/automod [anti_convite] [anti_flood] [escalonamento_warns]` — ativa/desativa os filtros (ou exibe o status atual sem parâmetros):
  - `anti_convite`: apaga links de convite do Discord e registra em `canal_logs`.
  - `anti_flood`: aplica timeout automático de 5 minutos e remove as mensagens ao detectar 5 mensagens em 5 segundos.
  - `escalonamento_warns`: aplica ban automático ao atingir 3 advertências ativas via `/warn`.

---

## 5. Sistema de XP e Ranking

- Membros ganham entre `15` e `25` XP por mensagem (cooldown de 60s por membro; mensagens no canal armadilha são ignoradas).
- `/xp [membro]` — exibe nível, XP atual, barra de progresso, mensagens contabilizadas e posição no ranking.
- `/ranking` — exibe o top 10 membros do servidor.
- `/dar-xp <membro> <quantidade>` *(staff)* — adiciona XP manualmente (1 a 100000), notificando level-up em `canal_levelup` se houver avanço.
- `/remover-xp <membro> <quantidade>` *(staff)* — remove XP manualmente (com suporte a redução de nível).
- `/resetar-xp <membro>` *(admin)* — zera XP e nível do membro.

---

## 6. Perfil em Imagem, Patentes e Badges

- `/perfil [membro]` — gera e envia o card visual em PNG (`900x470`) com patente atual (`Imperador`, `Imperatriz`, `Monarca`, `Fundadores`, `Conselheiro`, `Mensageiro`, `Shogun`, `Samurai`, `Aprendiz`, `Recrutados`, `Aliados`), nível/XP, datas, bio e badges.
- `/configurar-patentes` *(admin)* — vincula cada patente do `/perfil` ao cargo exato do servidor (sem parâmetros, lista o mapeamento atual).
- `/editar-perfil` — abre o formulário para o membro personalizar **bio**, **cor de destaque (hex)** e **URL de banner**.
  - **Segurança de banner:** apenas links públicos **`https://`** (PNG/JPEG/WebP, até 5 MB) são aceitos; `http://`, `localhost` e endereços internos/privados são bloqueados.
- `/badges [membro]` — lista todas as badges/conquistas do membro.
- `/dar-badge <membro> <nome>` *(staff)* — concede uma badge (até 12 por membro) e registra em `canal_logs`.
- `/remover-badge <membro> <nome>` *(staff)* — remove uma badge (com autocomplete) e registra em `canal_logs`.

---

## 7. Utilitários e Operação

- `/ping` — exibe a latência atual do bot.
- `/backup-db` *(apenas dono do bot)* — gera um snapshot consistente e validado (`PRAGMA integrity_check`) usando a SQLite Online Backup API e envia `bot.db` na sua DM.
- `/sync [escopo]` *(apenas dono do bot)* — sincroniza os Slash Commands manualmente (`servidor` sincroniza apenas o servidor atual sem alterar comandos globais; `global` sincroniza globalmente).
  - **Atenção:** usar `/sync escopo:servidor` em um servidor onde os comandos globais já estão registrados pode gerar comandos duplicados nesse servidor. Reserve `servidor` para servidores de desenvolvimento/teste e use `global` em produção.

---

## 8. Checklist rápido de validação

- [ ] **SERVER MEMBERS INTENT** e **MESSAGE CONTENT INTENT** ativados no Discord Developer Portal.
- [ ] `/configurar` executado e todos os canais/cargos exibidos corretamente.
- [ ] `/setup-regras` enviado no canal de regras.
- [ ] `/setup-tickets` enviado no canal de suporte.
- [ ] Teste de **abrir ticket** → canal privado criado na categoria com todos os cargos staff mencionados.
- [ ] Teste de **fechar ticket** → transcript `.txt` enviado no `canal_logs` e canal deletado após 5s.
- [ ] Teste de `/clear quantidade:1` e `/warn` → logs no `canal_logs` e resumo no `canal_punicoes`.
- [ ] Teste de `/perfil` e `/xp` → card PNG e progresso exibidos corretamente.
- [ ] Teste de `/backup-db` → arquivo `bot.db` íntegro recebido na DM do dono.
