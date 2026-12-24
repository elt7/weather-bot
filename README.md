# 🌦️ Bot de Clima para o Telegram

Bot em Python que mostra o **tempo atual**, a **previsão hora a hora**, os **próximos 5 dias**, a **cidade favorita** e **alertas** de qualquer lugar.

Os dados de clima vêm da [Open-Meteo](https://open-meteo.com/), que é gratuita e **não exige chave de API**. Se a Open-Meteo falhar (por exemplo, limite de uso no plano Free do Render), o bot usa automaticamente o [MET Norway](https://api.met.no/) para a previsão e o [Nominatim](https://nominatim.openstreetmap.org/) para buscar cidades. Você só precisa do token do seu bot no Telegram.

## O que o bot faz

- `/start` e `/menu` — menu principal com botões.
- `/clima` ou `/clima Manaus` — tempo atual (usa a cidade favorita se você não informar outra).
- `/horaria` ou `/horaria Manaus` — previsão das próximas 12 horas.
- `/previsao` ou `/previsao Manaus` — previsão dos próximos 5 dias.
- `/cidade` — mostra a cidade favorita; `/cidade Manaus` salva uma nova.
- `/alertas` — liga o alerta diário, escolhe o horário e ativa alertas de mudança no clima.
- `/ajuda` — lista todos os comandos.
- Digite o nome de uma cidade (ex.: `Manaus`) — mostra o tempo atual.
- Envie sua **localização** 📍 pelo Telegram, ou use o botão **📍 Enviar minha localização**.
- Nos cards de clima: **Por horário**, **5 dias**, **Atualizar**, **Salvar favorita**, **Alertas** e **Menu**.

### Alertas

- **⏰ Alerta diário**: resumo do dia no horário local da cidade favorita (`06:00`, `07:00`, `08:00`, `12:00`, `18:00`, `20:00` ou `/alertas diario 07:30`).
- **⚡ Alertas de mudança**: o bot verifica a cada 30 minutos e avisa chuva/tempestade se aproximando, virada de temperatura (≥ 5 °C) e vento forte (≥ 40 km/h), com intervalo mínimo de 3 horas por tipo de alerta.

## Como configurar

### 1. Crie o bot e pegue o token

1. No Telegram, abra uma conversa com o **@BotFather**.
2. Envie `/newbot`.
3. Escolha um nome de exibição (ex.: `Meu Bot de Clima`) e um nome de usuário terminado em `bot` (ex.: `meu_clima_diego_bot`).
4. O BotFather vai responder com um **token**, algo como `123456789:ABC...`. Guarde esse token e não compartilhe com ninguém.

### 2. Crie o ambiente virtual e instale as dependências

É necessário **Python 3.10 ou superior**.

**Linux / macOS:**

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

**Windows (PowerShell):**

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

### 3. Configure o token

Copie o arquivo de exemplo e coloque o seu token:

```bash
cp .env.example .env
```

No Windows: `copy .env.example .env`

Abra o arquivo `.env` e substitua o valor pelo token recebido do BotFather:

```
TELEGRAM_BOT_TOKEN=123456789:seu_token_aqui
```

Opcionalmente, defina `DB_PATH` para o arquivo SQLite (padrão: `./bot_data.db`).

### 4. Rode o bot

```bash
python bot.py
```

Quando aparecer `Bot iniciado`, abra o seu bot no Telegram e envie `/start`.
Para parar o bot, pressione `Ctrl+C` no terminal.

## Hospedar de graça 24/7 na nuvem (Render, Railway, Koyeb)

O bot funciona em dois modos:

- **Polling** (padrão): usado quando `WEBHOOK_URL` **não** está definida. Ideal para rodar no seu computador.
- **Webhook**: usado quando `WEBHOOK_URL` está definida. O bot escuta em `0.0.0.0:$PORT` e recebe as mensagens pela URL pública HTTPS, em um caminho secreto gerado a partir do token.

A fila de tarefas (`JobQueue`) dos alertas funciona nos dois modos.

Passo a passo:

1. Suba este repositório para o **GitHub** (não envie o arquivo `.env`).
2. Crie um serviço na plataforma escolhida e conecte o repositório:
   - **Render**: crie um **Web Service** (plano Free) usando o `Dockerfile`, ou use **New > Blueprint**, que lê o `render.yaml` automaticamente.
   - **Railway**: crie um projeto a partir do repositório do GitHub. Ele usa o `Dockerfile` (ou o `Procfile`). Gere um domínio público em **Settings > Networking**.
   - **Koyeb**: crie um **Web Service** a partir do GitHub, usando o `Dockerfile`, e copie a URL pública do serviço.
3. Em **variáveis de ambiente**, adicione:
   - `TELEGRAM_BOT_TOKEN` = o token do @BotFather
   - `WEBHOOK_URL` = a URL pública HTTPS do serviço, por exemplo `https://telegram-weather-bot.onrender.com`
   - `DB_PATH` = caminho do SQLite (opcional; padrão `./bot_data.db`)
4. Faça o deploy. Nos logs deve aparecer `Bot iniciado em modo webhook`. Depois envie `/start` para o bot no Telegram.

Dicas:

- No plano gratuito do Render, o serviço "dorme" após um tempo sem acessos. Para os alertas agendados continuarem 24/7, o melhor é um ping externo gratuito (como o UptimeRobot) em `GET /` a cada **10–14 minutos**.
- O disco do Render Free é efêmero: cidade favorita e alertas no SQLite podem ser zerados em um novo deploy ou restart. Os usuários salvam de novo com `/cidade` e `/alertas`.
- Se quiser rodar como *worker* com polling (Railway, por exemplo), basta **não** definir `WEBHOOK_URL`.

## Problemas comuns

- **`TELEGRAM_BOT_TOKEN não encontrado`**: confira se o arquivo `.env` existe na mesma pasta do `bot.py` e se o token foi preenchido.
- **`Unauthorized` / token inválido**: o token está errado ou foi revogado. Gere outro no @BotFather (comando `/token`).
- **Cidade não encontrada**: confira a grafia ou informe o estado junto, por exemplo `Belém, PA`.

## Observação

Para descobrir o nome da cidade a partir de uma localização enviada, o bot consulta o serviço gratuito Nominatim (OpenStreetMap). Se esse serviço não responder, o clima continua sendo mostrado normalmente, apenas sem o nome da cidade.

As previsões ficam em cache por 10 minutos, então os botões **Por horário**, **5 dias** e **Atualizar** (quando o cache ainda vale) reaproveitam a consulta recém-feita. Vários usuários na mesma cidade também compartilham esse cache.
