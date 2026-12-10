# Conectando Outros Agentes ao MuseControl-Blender (HTTP Local)

O `ponte.py` (`http://127.0.0.1:5050`) e a ponte interna do Blender (`http://127.0.0.1:5051`) já funcionam via **HTTP JSON local**, sem precisar de MCP.
Isso permite que **qualquer agente** — **OpenClaw**, **Kilo Code**, **Claude**, ou um script usando **FreeLLMAPI**, **Ollama (local)** ou **OpenRouter** — controle o Blender usando **exatamente as mesmas rotas que o Muse usa**.

---

## 1. Escolher qual agente está conectado no painel

1. Abra `http://127.0.0.1:5050/`.
2. No topo do painel (ao lado do seletor de versão `5.1.2 / 5.3.1`), escolha o agente no menu **`Agente:`** (`Muse`, `OpenClaw`, `Kilo Code`, `Claude`, `FreeLLMAPI`, `Ollama`, `OpenRouter` ou `Outro Agente HTTP`).
3. Clique em **`🔌 Conectar Agente`** para salvar modelo/URL opcionais (salvos em `agent_config.json`) e copiar o prompt pronto para colar no agente.

---

## 2. Rotas HTTP principais (`http://127.0.0.1:5050`)

| Ação | Método & Rota | Exemplo de Payload JSON |
|---|---|---|
| Ver status, versão (`5.1.2`/`5.3.1`) e agente | `GET /api/blender/status` | — |
| Abrir o Blender conectado (`:5051`) | `POST /api/blender/launch` | `{"version": "5.3.1"}` |
| Tirar foto da Viewport ou Câmera | `POST /api/scene/viewport` | `{"width": 640, "height": 360, "use_camera": false}` |
| Renderizar cena | `POST /api/scene/render` | `{"percentage": 50}` |
| Rodar Python (`bpy`) ao vivo | `POST /api/blender/exec_py` | `{"code": "import bpy\nbpy.ops.mesh.primitive_cube_add(size=2)"}` |
| Chamar operador `bpy.ops` | `POST /api/blender/op` | `{"op": "mesh.primitive_uv_sphere_add", "params": {"radius": 1.0}}` |
| Selecionar objeto | `POST /api/scene/select` | `{"name": "Cube"}` |
| Mover / girar / escalar objeto | `POST /api/scene/transform` | `{"name": "Cube", "location": [0, 0, 1.5]}` |
| Salvar `.blend` | `POST /api/scene/save` | `{}` |
| Iniciar gravação de sequência + MP4 | `POST /api/scene/record/start` | `{"keep_frames": true}` |
| Parar gravação e gerar MP4 (`ffmpeg`) | `POST /api/scene/record/stop` | `{"fps": "auto"}` |
| Ler/alterar agente ativo | `GET` / `POST /api/agent/config` | `{"active_agent": "claude"}` |
| Obter guia + prompt pronto em JSON | `GET /api/agent/guide` | — |

---

## 3. Como conectar cada agente

### OpenClaw / Kilo Code / Claude (com acesso a terminal ou HTTP)
Cole nas instruções/prompt do agente:

```text
Você está conectado ao MuseControl-Blender local em http://127.0.0.1:5050.
Para ver o estado da cena, faça GET http://127.0.0.1:5050/api/blender/status.
Para criar/editar objetos ou rodar código bpy ao vivo, faça POST http://127.0.0.1:5050/api/blender/exec_py com {"code": "..."}.
Para chamar operadores, faça POST http://127.0.0.1:5050/api/blender/op com {"op": "...", "params": {...}}.
Sempre após alterar a cena, chame POST http://127.0.0.1:5050/api/scene/viewport para capturar a imagem atualizada.
```

### FreeLLMAPI / Ollama / OpenRouter (via script Python simples)
Qualquer modelo gratuito (ex.: `Ollama` local em `http://127.0.0.1:11434`, `OpenRouter` `:free`, ou `FreeLLMAPI`) pode gerar comandos JSON e enviá-los com `requests.post`:

```python
import requests

PONTE = "http://127.0.0.1:5050"

# 1. Conferir se o Blender está conectado
print(requests.get(f"{PONTE}/api/blender/status").json())

# 2. Executar Python bpy gerado pelo modelo (Ollama / OpenRouter / FreeLLMAPI)
requests.post(f"{PONTE}/api/blender/exec_py", json={
    "code": "import bpy\nbpy.ops.mesh.primitive_monkey_add(location=(0, 0, 1))"
})

# 3. Atualizar a viewport (também aparece na janelinha ao vivo do painel!)
requests.post(f"{PONTE}/api/scene/viewport", json={"width": 640, "height": 360, "use_camera": False})
```

---

## 4. Viewport ao vivo destacável e gravação MP4 no painel
- Enquanto qualquer agente envia comandos para `http://127.0.0.1:5050`, a viewport única do painel atualiza em **Tempo Real** (sem piscar) e pode ser destacada com **`📌 Destacar`** para flutuar sobre qualquer aba — ou encaixada de volta com **`↩️ Encaixar`**.
- Para gravar o trabalho do agente em vídeo sem OBS, clique em **`🔴 Gravar`** na barra da viewport; ao clicar em **`⏹️ Parar`**, os frames são convertidos automaticamente em **`.mp4`** em `D:\MuseControl\renders\gravacoes\`.
