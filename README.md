# MuseControl-Blender (v9)

> **Controle remoto visual em HTML para operar o Blender 5.1.2 e 5.3.1 ao vivo pelo navegador — feito para humanos e agentes de IA (sem precisar configurar MCP).**
>
> **Visual HTML remote control to drive local Blender 5.1.2 and 5.3.1 live from any browser — built for both humans and browser-based AI agents (no MCP setup required).**

🇧🇷 [Ler em Português](#-português) | 🇺🇸 [Read in English](#-english)

---

## 🇧🇷 Português

### O que é o MuseControl-Blender?
O **MuseControl-Blender** transforma o **Blender 5.1.2 / 5.3.1+** local em um painel web simples em `http://127.0.0.1:5050/`.

Ele nasceu de uma necessidade real: eu não sabia mexer no Blender e minha IA de navegador também não alcançava o Blender instalado no meu PC. Criando uma ponte leve em Python + HTML, agora tanto **qualquer pessoa** quanto **qualquer agente de navegador ou CLI** consegue ver a cena, animar personagens, aplicar materiais PBR e disparar milhares de operadores do Blender com cliques ou chamadas HTTP simples — **sem precisar configurar servidor MCP**.

### Principais recursos (v9 — testada ao vivo no Blender 5.1.2 e 5.3.1)
- **Seletor de Versão & Agentes HTTP:** escolha no topo entre **Blender 5.1.2 / 5.3.1** e selecione qual agente está conectado (**Muse**, **OpenClaw**, **Kilo Code**, **Claude**, **FreeLLMAPI**, **Ollama**, **OpenRouter** ou **Outro Agente HTTP**), com prompt pronto em 1 clique (veja [AGENTS_HTTP_GUIDE.md](AGENTS_HTTP_GUIDE.md)).
- **Cockpit da Cena & Viewport ao Vivo (Tempo Real + Destacável):** foto da viewport (OpenGL) e da câmera ativa em **tempo real sem piscar**, com botão **`📌 Destacar`** para flutuar sobre qualquer aba e **`↩️ Encaixar`** de volta no lugar original.
- **Gravação em Sequência & Vídeo MP4:** botão **`🔴 Gravar`** na viewport ao vivo salva os frames em sequência (`renders/gravacoes/`) e gera automaticamente um vídeo **`.mp4`** via `ffmpeg` (em velocidade real ou timelapse `12fps`/`24fps`), sem precisar de OBS.
- **Lista de objetos, Transform & Timeline:** filtro/olho/exclusão segura, posição/rotação/escala numérica, câmera, render com miniatura e timeline completa.
- **Seletor de Animações & Keyframes (compatível com Blender 5.1 Slotted Actions):** busca e troca em 1 clique entre dezenas de animações (testado com personagem GLB de 56 animações), gravação e navegação de keyframes (`◆`) e limpeza de ações órfãs com confirmação.
- **Módulo 1 — Sequência de Animações (NLA):** encadeie várias animações numa mesma timeline com repetições, velocidade e transição suave (`blend_in`), timeline visual clicável e botão real **NLA Ligado/Desligado**.
- **Módulo 2 — Rig & Bones:** detecção automática de `Armature`, filtros de ossos por região do corpo (Cabeça, Tronco, Braços, Mãos, Pernas), busca global, giros rápidos (`-30° / -15° / +15° / +30°`), Raio-X, POSE/REST e keyframes de pose.
- **Módulo 3 — Material & Textura PBR:** alternância de sombreamento da viewport (`Sólido / Material Preview / Renderizado / Aramado`), 10 presets PBR (Ouro, Cromo, Vidro, Neon, Madeira, etc.), editor Principled BSDF completo (com `#hex` digitável e sliders sincronizados) e conexão de texturas de imagem (`Base Color`, `Normal Map` automático, `Roughness`, `Metallic`, `Emission`).
- **Módulo 4 — Catálogo Universal:** descoberta ao vivo de **2.700+ operadores** do Blender com busca em PT-BR/EN e formulário dinâmico de parâmetros, **todos os 83 modificadores** + pilha do objeto selecionado, e **atalhos de teclado** disparáveis em 1 clique.
- **Menus reais do Blender, Receitas em PT-BR & Modo Duplo:** acesso aos 660+ menus `*_MT_*`, receitas prontas, modo **Completo (Muse)** / **Simples (Everaldo)**, explorador `DIR`, Import/Export (`GLB`, `FBX`, `OBJ`, `STL`, `USD`) e execução Headless (`blender -b`).
- **Segurança por padrão:** toda ação destrutiva (apagar objeto/animação/material/modificador, aplicar modificador, novo projeto, zerar pose) exige confirmação explícita na página e no backend.

### Como rodar (Windows)
**Requisitos:**
- Windows 10/11
- [Blender 5.1.2 / 5.3.1+](https://www.blender.org/download/) instalado
- [Python 3.10+](https://www.python.org/downloads/) no `PATH`

**Passo a passo:**
1. Baixe ou clone este repositório.
2. Dê dois cliques em **`install_and_run.bat`** (ele instala `flask`, `flask-cors`, `pygetwindow`, `pyautogui`, sobe o servidor em `http://127.0.0.1:5050/` e abre o painel no navegador).
3. No topo do painel, escolha a versão no seletor (**Blender 5.1.2** ou **5.3.1**) e clique no botão laranja **"Abrir Blender (Conectado)"**.
4. Pronto! O status muda para **`CONECTADO (:5051)`** e você (ou sua IA de navegador) já pode controlar o Blender ao vivo.

*(Opcional via terminal: `pip install -r requirements.txt` e depois `python ponte.py`.)*

### Arquitetura (simples e sem MCP)
```text
Navegador / Agente Web / CLI  <── HTTP :5050 ──>  ponte.py (Flask)  <── HTTP :5051 ──>  blender_bridge.py (dentro do Blender 5.1+)
```
- **`controle.html`**: interface web única em tema escuro, pensada para humanos e agentes de navegador.
- **`ponte.py`**: servidor local Flask (`:5050`), tradução de erros para português simples, explorador de pastas e suporte headless (`blender -b`).
- **`blender_bridge.py`**: servidor leve dentro do Blender (`:5051`) usando apenas biblioteca padrão do Python + `bpy.app.timers` para executar tudo com segurança na thread principal do Blender.

### ⚠️ Aviso de Segurança (Uso Estritamente Local)
O MuseControl foi projetado **exclusivamente para uso local (`127.0.0.1`)**. Ele executa comandos e scripts Python diretamente no Blender do seu computador e **não possui autenticação/senha**.
- **Nunca** exponha as portas `5050` ou `5051` para a internet pública (não faça *port forwarding* no roteador nem abra em túneis públicos sem autenticação).
- Utilize apenas na sua própria máquina local.

### Roadmap (próximos passos planejados)
- Chat IA embutido direto no HTML (compatível com **Ollama local**, **OpenRouter**, **FreeLLMAPI** e outros provedores).
- Pontes no mesmo padrão visual para **Unity**, **Autodesk Maya** e **After Effects**.

---

## 🇺🇸 English

### What is MuseControl-Blender?
**MuseControl-Blender** turns a local **Blender 5.1.2 / 5.3.1+** installation into a clean, live web control panel at `http://127.0.0.1:5050/`.

It was created to solve a real problem: bridging local Blender with humans who don't know Blender's complex UI and with **browser-based AI agents** (or any HTTP/CLI tool) — **without needing MCP setup**.

### Highlights (v9 — tested live on Blender 5.1.2 and 5.3.1)
- **Live Scene Cockpit:** OpenGL viewport snapshots, real active-camera previews, live renders with thumbnails, object list (filter, visibility toggle, safe delete), numeric transforms, camera controls, and full timeline range control.
- **Animation Selector & Keyframes (Blender 5.1 Slotted Actions ready):** 1-click switching across dozens of actions (tested with a 56-animation GLB character), keyframe recording/navigation, and safe orphan cleanup.
- **NLA Animation Sequencer:** chain multiple animations on a single timeline with repeat count, speed scaling, smooth `blend_in` transitions, visual clickable timeline, and true NLA mute/reset toggle.
- **Rig & Bones:** auto-detects `Armature`, groups bones by body region, global search, quick angle increments (`±15° / ±30°`), X-Ray, `POSE/REST`, and bone/full-pose keyframes.
- **PBR Materials & Textures:** viewport shading switcher, 10 built-in PBR presets (Gold, Chrome, Glass, Neon, Wood, etc.), Principled BSDF editor (with typed `#hex` inputs & synced sliders), and image texture wiring (`Base Color`, automatic `Normal Map` node, `Roughness`, `Metallic`, `Emission`).
- **Universal Catalog:** live introspection of **2,700+ Blender operators** with dynamic RNA parameter forms, **all 83 modifiers** + active object modifier stack, and 1-click keyboard shortcuts.
- **Safe by design:** destructive operations require explicit confirmation in both UI and backend.

### Quick Start (Windows)
1. Install **Blender 5.1.2 / 5.3.1+** and **Python 3.10+**.
2. Clone or download this repository.
3. Double-click **`install_and_run.bat`** (or run `pip install -r requirements.txt && python ponte.py`).
4. Open `http://127.0.0.1:5050/`, choose your Blender version (**5.1.2** or **5.3.1**), and click **"Abrir Blender (Conectado)"**.

### ⚠️ Security Notice (Local Use Only)
MuseControl is designed **strictly for local use (`127.0.0.1`)**. It executes Python code and Blender operators on your machine with **no built-in authentication**.
- **Never** expose ports `5050` or `5051` to the public internet (do not port-forward or publish via unauthenticated public tunnels).
- Run locally on your own workstation only.

### Roadmap
- Built-in AI chat panel supporting **Ollama (local)**, **OpenRouter**, **FreeLLMAPI**, and more.
- Matching HTML remote-control bridges for **Unity**, **Autodesk Maya**, and **After Effects**.

---

## Autor / Author
Criado por **Everaldo Pê Jota Treze** (2026).

> *Aviso / Disclaimer: Projeto open-source independente da comunidade, sem afiliação oficial com a Blender Foundation ou quaisquer serviços de IA de terceiros. Funciona com qualquer navegador moderno ou agente web.*

## Licença / License
Distribuído sob a licença **MIT**. Veja o arquivo [LICENSE](LICENSE) para detalhes.
