# 💳 Finance — Open Finance (Estilo Pierre + Pluggy + PWA)

App de finanças pessoais **100% Open Finance** com backend **FastAPI + SQLite**, integração em tempo real com **Pluggy**, motor automático de insights estilo Pierre e suporte a **PWA instalável no celular** (além de compatibilidade com Capacitor Android).

## Principais Recursos
- **Pluggy Open Finance em tempo real**:
  - Conexão segura via **Pluggy Connect Widget** (chaves sempre protegidas no backend).
  - **Contas Bancárias** (saldo real, conta corrente/poupança) e **Cartões de Crédito** (fatura atual, limite total/disponível, barra de uso, fechamento/vencimento e histórico de faturas `GET /bills`).
  - Importação automática de transações (`GET /v2/transactions` com paginação por cursor), deduplicação e recategorização em massa por estabelecimento (preservada em sincronizações futuras).
  - **Webhooks** (`POST /api/pluggy/webhook` com validação HMAC `X-Pluggy-Signature`) + atualização ao vivo na tela via **SSE (`GET /api/events`)**.
- **Inteligência Financeira (Estilo Pierre)**:
  - **Projeção de fechamento do mês** (média diária, previsão de despesas/saldo e limite diário seguro sugerido).
  - **Score de Saúde Financeira (0–100)**.
  - **Detector automático de assinaturas e cobranças recorrentes** (custo mensal, anual e próxima cobrança prevista).
  - **Top Estabelecimentos** do mês (normalização de nomes como `IFD*` → `iFood`, `Uber`, etc.).
  - **Alertas e sugestões de economia** (anomalias por categoria vs média dos últimos 3 meses, estouro de orçamento, uso alto de limite de cartão, vencimento próximo de fatura e meta de taxa de poupança).
- **PWA Instalável no Celular**:
  - Funciona como aplicativo em tela cheia no Android (Chrome → *Instalar aplicativo*) e iPhone (Safari → *Adicionar à Tela de Início*), sem precisar instalar Android Studio nem gerar APK.

---

## Como rodar localmente (Windows CMD)

1. Crie o arquivo `.env` a partir do modelo e coloque `PLUGGY_CLIENT_ID` e `PLUGGY_CLIENT_SECRET`:
   ```cmd
   copy .env.example .env
   notepad .env
   ```
2. Inicie o servidor (somente no seu PC, mais seguro):
   ```cmd
   .venv\Scripts\uvicorn main:app --reload --host 127.0.0.1 --port 8000
   ```
3. Abra `http://localhost:8000` e clique em **+ Conectar banco**.

---

## Hospedagem Gratuita 24/7 na Nuvem (Oracle Cloud Always Free / AWS EC2)

1. Crie uma VM Linux gratuita (ex.: **Oracle Cloud Free Tier Always Free** ou **AWS EC2 Free Tier**) e instale Docker + Docker Compose.
2. Aponte um domínio gratuito (ex.: [DuckDNS](https://www.duckdns.org/)) para o IP público da VM e libere as portas `80` e `443` no firewall.
3. Clone o repositório na VM, crie o `.env` com suas chaves Pluggy + `PLUGGY_WEBHOOK_SECRET` + `PLUGGY_WEBHOOK_URL=https://seu-dominio/api/pluggy/webhook`.
4. Copie `Caddyfile.example` para `Caddyfile`, gere o hash da sua senha pessoal com:
   ```bash
   docker run --rm caddy:2-alpine caddy hash-password --plaintext "SUA_SENHA_FORTE"
   ```
5. Descomente o bloco `caddy` no `docker-compose.yml` e suba tudo com HTTPS automático e disco persistente (`./data/finance.db`):
   ```bash
   docker compose up -d --build
   ```
6. Abra `https://seu-dominio` no Chrome do celular e toque em **Instalar aplicativo** (PWA).

---

## Gerar APK Android automaticamente no GitHub (sem Android Studio)
O workflow `.github/workflows/build-android.yml` compila o APK automaticamente na nuvem sempre que você enviar código para a branch `main` (ou clicar em **Run workflow** manualmente):
1. Dê `git push` para o seu repositório no GitHub.
2. Abra a aba **Actions → Build Android APK & Test Backend** no GitHub.
3. Baixe o artefato **`finance-android-apk`** (`app-debug.apk`) e instale no seu Android.
4. No app instalado, vá em **Configurações → Conexão com o Servidor (API)** e informe a URL do seu servidor (ex.: `https://seu-dominio` ou `http://SEU_IP_LOCAL:8000` na rede Wi-Fi de casa).

---

## Testes Automatizados
```cmd
.venv\Scripts\pytest -v
```
