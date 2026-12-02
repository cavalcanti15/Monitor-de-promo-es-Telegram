# Monitor de Promoções do Telegram

App local para acompanhar mensagens novas nos grupos e canais escolhidos, aplicar regras de palavras e avisar quando algo combinar.

## O que mudou nesta versão

- Usa a sessão da sua conta do Telegram pelo Telethon. Não precisa adicionar um bot a cada grupo.
- Mostra os grupos e canais da conta e permite escolher quais acompanhar. Em uma instalação nova, nenhum grupo é monitorado até você marcar um ou ativar explicitamente “Monitorar todos”.
- Regras com termos obrigatórios, alternativas e palavras para ignorar.
- Notificações locais no Windows e opção de guardar o alerta em Mensagens Salvas.
- Evita repetir um alerta para a mesma mensagem.
- API HASH e sessão ficam no armazenamento protegido nativo da plataforma. O arquivo de configuração guarda apenas regras, preferências e IDs de grupos.
- Ao atualizar de uma versão antiga, tenta migrar o API HASH e a sessão do arquivo para o armazenamento protegido e remove esses campos do arquivo após confirmar a migração.

## Windows é a opção recomendada para monitoramento contínuo

O app mantém a conexão com o Telegram enquanto estiver aberto; pode deixá-lo minimizado na barra de tarefas. Se fechar o app ou desligar o computador, a escuta para. No Android, o sistema pode suspender ou encerrar o processo quando o app fica em segundo plano, então não prometemos alertas contínuos com o app fechado. Para esse uso, deixe o app em primeiro plano ou use a versão Windows.

## Segurança e privacidade

- Crie seu API ID e API HASH em https://my.telegram.org.
- Digite API ID, API HASH, código de login e senha de duas etapas somente no app. Não os envie em chats ou grupos.
- O app lê e filtra as mensagens no próprio dispositivo; não há um servidor deste projeto recebendo o conteúdo dos grupos.
- Se você ativar Mensagens Salvas, o app envia o alerta correspondente apenas para a sua própria conversa de Mensagens Salvas.
- A conexão MTProto permanece sujeita aos termos e às regras da API do Telegram.

## Executar no Windows

Requer Python 3.10 ou superior.

~~~powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt "flet[all]==1.1.0"
flet run main.py
~~~

## Gerar os aplicativos

~~~bash
flet build windows --project MonitorPromocoes --org br.com.cavalcanti15
flet build apk --project MonitorPromocoes --org br.com.cavalcanti15
~~~

Os workflows do GitHub Actions geram artefatos de Windows e Android nos pull requests para validar o empacotamento. O Windows é distribuído como uma pasta compactada; extraia e abra o executável que está dentro dela.

Depois que uma mudança do app é integrada à branch principal, o workflow de release publica os dois downloads na aba **Releases**: `MonitorPromocoes-Windows.zip` e `MonitorPromocoes-Android.apk`. Cada publicação recebe uma versão `v0.1.x`.

## Limitações conhecidas

- O monitor acompanha grupos e canais do Telegram. Ele não consulta preços diretamente em lojas nem descobre promoções fora desses chats.
- O Windows precisa estar ligado e com o app aberto para receber mensagens em tempo real.
- O Android pode suspender o processo em segundo plano; o APK serve para uso com o app aberto, não como promessa de vigilância permanente.
