# Sistema de Mercado — versão com servidor

Um computador roda o **servidor** (com o banco de dados). Os caixas e o escritório abrem o sistema pelo navegador, na mesma rede (Wi-Fi ou cabo).

## Instalar (só no computador servidor)

1. Instale o Python 3.9 ou mais novo: https://www.python.org/downloads/
   Na instalação, marque **"Add python.exe to PATH"**.
2. Copie esta pasta inteira (`mercado_servidor`) para o computador servidor, por exemplo em `C:\Mercado`.
3. Dê dois cliques em **`iniciar.bat`**.

Não precisa instalar mais nada: o sistema usa só o que já vem com o Python.

A janela preta mostra os endereços:

```
Neste computador:   http://localhost:8000
Nos outros caixas:  http://192.168.0.10:8000
```

**Deixe essa janela aberta** enquanto o mercado funcionar. Se fechar, os caixas param.

## Primeiro acesso

1. Abra `http://localhost:8000` no servidor.
2. Crie o usuário administrador. Se quiser, marque a opção de carregar os produtos de exemplo.
3. Em **Usuários**, crie um login para cada operador de caixa e para os gerentes.
4. Em **Configurações**, preencha o CNPJ e o endereço (aparecem no cupom) e o desconto máximo que o caixa pode dar.

## Nos caixas

Em cada computador de caixa, abra o Chrome ou o Edge no endereço "Nos outros caixas" (ex.: `http://192.168.0.10:8000`). Depois, salve o endereço nos favoritos.
Cada operador entra com o próprio login e abre o **seu** caixa, informando o nome do terminal (Caixa 1, Caixa 2…) e o fundo de troco.

Se os outros computadores não conseguirem abrir: na primeira execução, o Windows pergunta se libera o Python no firewall. Responda **Permitir em redes privadas**.
Se a pergunta não apareceu, rode este comando no servidor como administrador:

```powershell
netsh advfirewall firewall add rule name="Sistema de Mercado" dir=in action=allow protocol=TCP localport=8000
```

Dica: peça a quem cuida da rede para fixar o IP do servidor no roteador. Assim o endereço dos caixas não muda.

## Perfis

| Perfil | Pode |
|---|---|
| Operador(a) de caixa | abrir e fechar o próprio caixa, vender, fazer sangria e suprimento, cadastrar cliente, receber fiado e ver só as próprias vendas |
| Gerente | tudo do caixa, mais produtos, estoque, fornecedores, limite de fiado, cancelar vendas, ver todos os caixas e os relatórios |
| Administrador(a) | tudo, mais usuários, configurações e backup |

## Backup

- O banco fica em `dados\mercado.db`.
- O servidor faz sozinho **uma cópia por dia** em `dados\backups` e guarda os últimos 30 dias.
- Em **Configurações → Baixar backup agora**, o administrador baixa uma cópia. Guarde-a fora do computador (pen drive, nuvem).
- **Para restaurar:** feche o servidor, substitua `dados\mercado.db` pelo arquivo de backup (renomeado para `mercado.db`) e inicie de novo.

## Trocar a porta

Se a porta 8000 estiver ocupada, edite o `iniciar.bat` e troque a linha `python servidor.py` por:

```
set PORTA=8080
python servidor.py
```

## Limites

- O cupom é **não fiscal**. O sistema não emite NFC-e: para isso seria preciso integrar com a SEFAZ e ter um certificado digital.
- O sistema foi feito para a rede interna do mercado. Não o exponha direto na internet sem HTTPS na frente.
