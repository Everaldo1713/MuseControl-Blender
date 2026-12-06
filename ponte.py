"""
MuseControl v2 - Ponte Local HTML <-> Windows & Blender 5.1.2
Serve a interface controle.html em http://127.0.0.1:5050 e conecta:
  1. Cockpit da Cena Live (viewport, objetos, posição/rotação/escala, câmera, timeline, render)
  2. Menus reais do Blender 5.1.2 (File, Edit, Render, Window, Help + 685 menus *_MT_*)
  3. Importar/Exportar (FBX, GLB, OBJ) com histórico persistente
  4. Blender Headless (CLI: blender -b) sem precisar abrir janela
  5. Explorador estilo DIR do MS-DOS
"""

from flask import Flask, jsonify, request, send_from_directory
from flask_cors import CORS
import subprocess
import urllib.request
import urllib.error
import urllib.parse
import json
import time
import glob
import os
import shutil
import datetime
import re

try:
    import pygetwindow as gw
except Exception:
    gw = None

try:
    import pyautogui
except Exception:
    pyautogui = None

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
BRIDGE_SCRIPT = os.path.join(BASE_DIR, "blender_bridge.py")
RENDERS_DIR = os.path.join(BASE_DIR, "renders")
EXPORTS_DIR = os.path.join(BASE_DIR, "exports")
IO_HISTORY_FILE = os.path.join(BASE_DIR, "io_history.json")
os.makedirs(RENDERS_DIR, exist_ok=True)
os.makedirs(EXPORTS_DIR, exist_ok=True)

BLENDER_BRIDGE_URL = os.environ.get("MUSECONTROL_BLENDER_URL", "http://127.0.0.1:5051")
SERVER_PORT = int(os.environ.get("MUSECONTROL_PORT", "5050"))

app = Flask(__name__)
CORS(app)


# ---------------------------------------------------------------------------
# Tradução de erros técnicos para avisos claros em português
# ---------------------------------------------------------------------------

def traduzir_erro_pt(msg):
    txt = str(msg or "").strip()
    low = txt.lower()
    if not txt:
        return "Ocorreu um erro desconhecido. Tente novamente."
    if "winerror 10061" in low or "connection refused" in low or "não respondeu" in low or "ponte interna" in low:
        return "O Blender ainda não está conectado ao MuseControl. Clique no botão laranja 'Abrir Blender 5.1.2 (Conectado)' no topo da página."
    if "timed out" in low or "timeout" in low:
        return "O Blender demorou mais que o esperado para responder. Ele pode estar renderizando ou esperando você fechar uma janela aberta dentro do Blender."
    if "no such file" in low or "cannot find" in low or "file not found" in low or "não encontrado" in low:
        return txt if "não encontrado" in low else f"O arquivo não foi encontrado ({txt}). Confira o caminho ou escolha o arquivo na aba DIR."
    if "permission denied" in low or "access is denied" in low:
        return f"Sem permissão para acessar o arquivo ou pasta ({txt}). Verifique se o arquivo não está bloqueado por outro programa."
    if "context is incorrect" in low or "poll() failed" in low:
        return "O Blender não permitiu executar esse comando agora (verifique se está no modo correto — ex: Modo Objeto — e se há um objeto selecionado)."
    if "'action' object has no attribute 'fcurves'" in low:
        return "No Blender 5.1 as animações usam Slotted Actions (não existe mais action.fcurves direto). Use os botões de Animação e Keyframe do MuseControl."
    m_key = re.search(r'bpy_prop_collection\[key\]:\s*key\s+"([^"]+)"\s+not found', txt)
    if m_key:
        return f"O item '{m_key.group(1)}' não foi encontrado no Blender. Confira o nome exato na lista."
    m_attr = re.search(r"'([^']+)'\s+object has no attribute\s+'([^']+)'", txt)
    if m_attr:
        return f"Erro no script Python: o objeto '{m_attr.group(1)}' não possui a propriedade ou função '{m_attr.group(2)}' nesta versão do Blender (5.1)."
    m_name = re.search(r"name '([^']+)' is not defined", txt)
    if m_name:
        return f"Erro no script Python: o nome '{m_name.group(1)}' não foi definido."
    if "invalid syntax" in low or "syntaxerror" in low:
        return f"Erro de escrita (sintaxe) no script Python: {txt}"
    if "nonetype" in low and "has no attribute" in low:
        return "Erro no script Python: tentou usar um objeto ou dado vazio (None). Verifique se o objeto existe e está selecionado."
    if "api key" in low or "chave" in low:
        return "O modelo precisa de chave configurada para executar essa ação."
    return txt


def _enrich_error(data):
    if isinstance(data, dict) and not data.get("ok", True):
        raw_err = data.get("error") or data.get("message") or ""
        data["friendly_error"] = traduzir_erro_pt(raw_err)
    return data


# ---------------------------------------------------------------------------
# Histórico persistente de Importar / Exportar
# ---------------------------------------------------------------------------

def _load_io_history():
    if not os.path.isfile(IO_HISTORY_FILE):
        return []
    try:
        with open(IO_HISTORY_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, list) else []
    except Exception:
        return []


def _append_io_history(action, fmt, filepath, mode="Live", ok=True, note=""):
    hist = _load_io_history()
    hist.insert(0, {
        "timestamp": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "action": action,      # IMPORT ou EXPORT
        "format": fmt.upper(),
        "filepath": filepath,
        "filename": os.path.basename(filepath) if filepath else "",
        "mode": mode,
        "ok": bool(ok),
        "note": note,
    })
    hist = hist[:50]
    try:
        with open(IO_HISTORY_FILE, "w", encoding="utf-8") as f:
            json.dump(hist, f, ensure_ascii=False, indent=2)
    except Exception:
        pass
    return hist


# ---------------------------------------------------------------------------
# Descoberta do executável do Blender
# ---------------------------------------------------------------------------

def encontrar_blender():
    env_path = os.environ.get("BLENDER_EXE")
    if env_path and os.path.isfile(env_path):
        return env_path

    in_path = shutil.which("blender")
    if in_path:
        return in_path

    candidatos = sorted(
        glob.glob(r"C:\Program Files\Blender Foundation\Blender *\blender.exe"),
        reverse=True,
    )
    if candidatos:
        return candidatos[0]

    return r"C:\Program Files\Blender Foundation\Blender 5.1\blender.exe"


BLENDER_EXE = encontrar_blender()


# ---------------------------------------------------------------------------
# Helpers de janela do Windows e comunicação com a ponte interna do Blender
# ---------------------------------------------------------------------------

def focar_janela(titulo_parcial):
    if gw is None:
        return False
    try:
        janelas = gw.getWindowsWithTitle(titulo_parcial)
        if janelas:
            janela = janelas[0]
            if janela.isMinimized:
                janela.restore()
            janela.activate()
            time.sleep(0.2)
            return True
    except Exception:
        pass
    return False


def blender_janela_aberta():
    if gw is None:
        return False
    try:
        return bool(gw.getWindowsWithTitle("Blender"))
    except Exception:
        return False


def bridge_request(path, method="GET", payload=None, timeout=20.0):
    url = BLENDER_BRIDGE_URL + path
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return _enrich_error(json.loads(raw)), resp.status
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            return _enrich_error(json.loads(raw)), e.code
        except Exception:
            return _enrich_error({"ok": False, "error": raw or str(e)}), e.code
    except Exception as e:
        return _enrich_error({
            "ok": False,
            "connected": False,
            "error": f"Ponte interna do Blender não respondeu ({e}).",
        }), 503


# ---------------------------------------------------------------------------
# Mapa estático de fallback do Menu File (Blender 5.1.2)
# ---------------------------------------------------------------------------

STATIC_FILE_MENU = {
    "id": "TOPBAR_MT_file",
    "label": "File",
    "offline_preview": True,
    "items": [
        {
            "type": "menu",
            "id": "TOPBAR_MT_file_new",
            "text": "New",
            "shortcut": "Ctrl+N",
            "children": [
                {"type": "operator", "id": "wm.read_homefile", "text": "General", "ctx": "EXEC_DEFAULT", "props": {"app_template": ""}},
                {"type": "operator", "id": "wm.read_homefile", "text": "2D Animation", "ctx": "EXEC_DEFAULT", "props": {"app_template": "2D_Animation"}},
                {"type": "operator", "id": "wm.read_homefile", "text": "Sculpting", "ctx": "EXEC_DEFAULT", "props": {"app_template": "Sculpting"}},
                {"type": "operator", "id": "wm.read_homefile", "text": "Storyboarding", "ctx": "EXEC_DEFAULT", "props": {"app_template": "Storyboarding"}},
                {"type": "operator", "id": "wm.read_homefile", "text": "VFX", "ctx": "EXEC_DEFAULT", "props": {"app_template": "VFX"}},
                {"type": "operator", "id": "wm.read_homefile", "text": "Video Editing", "ctx": "EXEC_DEFAULT", "props": {"app_template": "Video_Editing"}},
            ],
        },
        {"type": "operator", "id": "wm.open_mainfile", "text": "Open...", "shortcut": "Ctrl+O", "ctx": "INVOKE_AREA", "has_filepath": True, "props": {}},
        {"type": "menu", "id": "TOPBAR_MT_file_open_recent", "text": "Open Recent", "shortcut": "Shift+Ctrl+O", "children": [{"type": "label", "text": "(Conecte o Blender para listar arquivos recentes)"}]},
        {"type": "operator", "id": "wm.revert_mainfile", "text": "Revert", "ctx": "INVOKE_AREA", "props": {}},
        {
            "type": "menu",
            "id": "TOPBAR_MT_file_recover",
            "text": "Recover",
            "children": [
                {"type": "operator", "id": "wm.recover_last_session", "text": "Last Session", "ctx": "EXEC_DEFAULT", "props": {}},
                {"type": "operator", "id": "wm.recover_auto_save", "text": "Auto Save...", "ctx": "INVOKE_DEFAULT", "props": {}},
            ],
        },
        {"type": "separator"},
        {"type": "operator", "id": "wm.save_mainfile", "text": "Save", "shortcut": "Ctrl+S", "ctx": "EXEC_AREA", "has_filepath": True, "props": {}},
        {"type": "operator", "id": "wm.save_as_mainfile", "text": "Save As...", "shortcut": "Shift+Ctrl+S", "ctx": "INVOKE_AREA", "has_filepath": True, "props": {}},
        {"type": "operator", "id": "wm.save_as_mainfile", "text": "Save Copy...", "ctx": "INVOKE_AREA", "has_filepath": True, "props": {"copy": True}},
        {"type": "operator", "id": "wm.save_mainfile", "text": "Save Incremental", "shortcut": "Ctrl+Alt+S", "ctx": "EXEC_AREA", "props": {"incremental": True}},
        {"type": "separator"},
        {"type": "operator", "id": "wm.link", "text": "Link...", "ctx": "INVOKE_AREA", "has_filepath": True, "props": {}},
        {"type": "operator", "id": "wm.append", "text": "Append...", "ctx": "INVOKE_AREA", "has_filepath": True, "props": {}},
        {
            "type": "menu",
            "id": "TOPBAR_MT_file_previews",
            "text": "Data Previews",
            "children": [
                {"type": "operator", "id": "wm.previews_ensure", "text": "Refresh Data-Block Previews", "ctx": "EXEC_DEFAULT", "props": {}},
                {"type": "operator", "id": "wm.previews_batch_generate", "text": "Batch-Generate Previews...", "ctx": "INVOKE_DEFAULT", "props": {}},
                {"type": "operator", "id": "wm.previews_clear", "text": "Clear Data-Block Previews...", "ctx": "INVOKE_DEFAULT", "props": {}},
                {"type": "operator", "id": "wm.previews_batch_clear", "text": "Batch-Clear Previews...", "ctx": "INVOKE_DEFAULT", "props": {}},
            ],
        },
        {"type": "separator"},
        {
            "type": "menu",
            "id": "TOPBAR_MT_file_import",
            "text": "Import",
            "children": [
                {"type": "operator", "id": "wm.alembic_import", "text": "Alembic (.abc)", "ctx": "INVOKE_DEFAULT", "has_filepath": True, "props": {}},
                {"type": "operator", "id": "wm.usd_import", "text": "Universal Scene Description (.usd*)", "ctx": "INVOKE_DEFAULT", "has_filepath": True, "props": {}},
                {"type": "operator", "id": "wm.grease_pencil_import_svg", "text": "SVG as Grease Pencil", "ctx": "INVOKE_DEFAULT", "has_filepath": True, "props": {}},
                {"type": "operator", "id": "wm.obj_import", "text": "Wavefront (.obj)", "ctx": "INVOKE_DEFAULT", "has_filepath": True, "props": {}},
                {"type": "operator", "id": "wm.ply_import", "text": "Stanford PLY (.ply)", "ctx": "INVOKE_DEFAULT", "has_filepath": True, "props": {}},
                {"type": "operator", "id": "wm.stl_import", "text": "STL (.stl)", "ctx": "INVOKE_DEFAULT", "has_filepath": True, "props": {}},
                {"type": "operator", "id": "wm.fbx_import", "text": "FBX (.fbx)", "ctx": "INVOKE_DEFAULT", "has_filepath": True, "props": {}},
                {"type": "operator", "id": "import_anim.bvh", "text": "Motion Capture (.bvh)", "ctx": "INVOKE_DEFAULT", "has_filepath": True, "props": {}},
                {"type": "operator", "id": "import_curve.svg", "text": "Scalable Vector Graphics (.svg)", "ctx": "INVOKE_DEFAULT", "has_filepath": True, "props": {}},
                {"type": "operator", "id": "import_scene.fbx", "text": "FBX (.fbx) (Legacy)", "ctx": "INVOKE_DEFAULT", "has_filepath": True, "props": {}},
                {"type": "operator", "id": "import_scene.gltf", "text": "glTF 2.0 (.glb/.gltf)", "ctx": "INVOKE_DEFAULT", "has_filepath": True, "props": {}},
            ],
        },
        {
            "type": "menu",
            "id": "TOPBAR_MT_file_export",
            "text": "Export",
            "children": [
                {"type": "operator", "id": "wm.alembic_export", "text": "Alembic (.abc)", "ctx": "INVOKE_DEFAULT", "has_filepath": True, "props": {}},
                {"type": "operator", "id": "wm.usd_export", "text": "Universal Scene Description (.usd*)", "ctx": "INVOKE_DEFAULT", "has_filepath": True, "props": {}},
                {"type": "operator", "id": "wm.grease_pencil_export_svg", "text": "Grease Pencil as SVG", "ctx": "INVOKE_DEFAULT", "has_filepath": True, "props": {}},
                {"type": "operator", "id": "wm.grease_pencil_export_pdf", "text": "Grease Pencil as PDF", "ctx": "INVOKE_DEFAULT", "has_filepath": True, "props": {}},
                {"type": "operator", "id": "wm.obj_export", "text": "Wavefront (.obj)", "ctx": "INVOKE_DEFAULT", "has_filepath": True, "props": {}},
                {"type": "operator", "id": "wm.ply_export", "text": "Stanford PLY (.ply)", "ctx": "INVOKE_DEFAULT", "has_filepath": True, "props": {}},
                {"type": "operator", "id": "wm.stl_export", "text": "STL (.stl)", "ctx": "INVOKE_DEFAULT", "has_filepath": True, "props": {}},
                {"type": "operator", "id": "export_anim.bvh", "text": "Motion Capture (.bvh)", "ctx": "INVOKE_DEFAULT", "has_filepath": True, "props": {}},
                {"type": "operator", "id": "export_scene.fbx", "text": "FBX (.fbx)", "ctx": "INVOKE_DEFAULT", "has_filepath": True, "props": {}},
                {"type": "operator", "id": "export_scene.gltf", "text": "glTF 2.0 (.glb/.gltf)", "ctx": "INVOKE_DEFAULT", "has_filepath": True, "props": {}},
            ],
        },
        {"type": "operator", "id": "wm.collection_export_all", "text": "Export All Collections", "ctx": "EXEC_DEFAULT", "props": {}},
        {"type": "separator"},
        {
            "type": "menu",
            "id": "TOPBAR_MT_file_external_data",
            "text": "External Data",
            "children": [
                {"type": "operator", "id": "file.autopack_toggle", "text": "Automatically Pack Resources", "ctx": "EXEC_DEFAULT", "props": {}},
                {"type": "operator", "id": "file.pack_all", "text": "Pack Resources", "ctx": "EXEC_DEFAULT", "props": {}},
                {"type": "operator", "id": "file.unpack_all", "text": "Unpack Resources", "ctx": "INVOKE_DEFAULT", "props": {}},
                {"type": "operator", "id": "file.pack_libraries", "text": "Pack Linked Libraries", "ctx": "EXEC_DEFAULT", "props": {}},
                {"type": "operator", "id": "file.unpack_libraries", "text": "Unpack Linked Libraries", "ctx": "EXEC_DEFAULT", "props": {}},
                {"type": "operator", "id": "file.make_paths_relative", "text": "Make Paths Relative", "ctx": "EXEC_DEFAULT", "props": {}},
                {"type": "operator", "id": "file.make_paths_absolute", "text": "Make Paths Absolute", "ctx": "EXEC_DEFAULT", "props": {}},
                {"type": "operator", "id": "file.report_missing_files", "text": "Report Missing Files", "ctx": "EXEC_DEFAULT", "props": {}},
                {"type": "operator", "id": "file.find_missing_files", "text": "Find Missing Files...", "ctx": "INVOKE_DEFAULT", "props": {}},
            ],
        },
        {
            "type": "menu",
            "id": "TOPBAR_MT_file_cleanup",
            "text": "Clean Up",
            "children": [
                {"type": "operator", "id": "outliner.orphans_purge", "text": "Purge Unused Data...", "ctx": "INVOKE_DEFAULT", "props": {}},
                {"type": "operator", "id": "outliner.orphans_manage", "text": "Manage Unused Data...", "ctx": "INVOKE_DEFAULT", "props": {}},
            ],
        },
        {"type": "separator"},
        {
            "type": "menu",
            "id": "TOPBAR_MT_file_defaults",
            "text": "Defaults",
            "children": [
                {"type": "operator", "id": "wm.save_homefile", "text": "Save Startup File", "ctx": "INVOKE_DEFAULT", "props": {}},
                {"type": "operator", "id": "wm.read_factory_settings", "text": "Load Factory Settings", "ctx": "INVOKE_DEFAULT", "props": {}},
            ],
        },
        {"type": "separator"},
        {"type": "operator", "id": "wm.quit_blender", "text": "Quit", "shortcut": "Ctrl+Q", "ctx": "EXEC_DEFAULT", "props": {}},
    ],
}


# ---------------------------------------------------------------------------
# Rotas principais (HTML e arquivos estáticos)
# ---------------------------------------------------------------------------

@app.route("/")
def index():
    return send_from_directory(BASE_DIR, "controle.html")


@app.route("/renders/<path:filename>")
def serve_render(filename):
    resp = send_from_directory(RENDERS_DIR, filename)
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return resp


# ---------------------------------------------------------------------------
# Rotas do Cockpit da Cena Live (Itens 1 a 6)
# ---------------------------------------------------------------------------

@app.route("/api/scene/viewport", methods=["POST"])
def api_scene_viewport():
    body = request.get_json(silent=True) or {}
    data, code = bridge_request("/scene/viewport", method="POST", payload=body, timeout=30.0)
    if code == 200 and data.get("ok") and data.get("image_name"):
        data["image_url"] = f"/renders/{data['image_name']}"
    return jsonify(data), code


@app.route("/api/scene/render", methods=["POST"])
def api_scene_render():
    body = request.get_json(silent=True) or {}
    data, code = bridge_request("/scene/render", method="POST", payload=body, timeout=180.0)
    if code == 200 and data.get("ok") and data.get("image_name"):
        data["image_url"] = f"/renders/{data['image_name']}"
    return jsonify(data), code


@app.route("/api/scene/select", methods=["POST"])
def api_scene_select():
    body = request.get_json(silent=True) or {}
    data, code = bridge_request("/scene/select", method="POST", payload=body, timeout=10.0)
    return jsonify(data), code


@app.route("/api/scene/toggle_visibility", methods=["POST"])
def api_scene_toggle_visibility():
    body = request.get_json(silent=True) or {}
    data, code = bridge_request("/scene/toggle_visibility", method="POST", payload=body, timeout=10.0)
    return jsonify(data), code


@app.route("/api/scene/transform", methods=["POST"])
def api_scene_transform():
    body = request.get_json(silent=True) or {}
    data, code = bridge_request("/scene/transform", method="POST", payload=body, timeout=10.0)
    return jsonify(data), code


@app.route("/api/scene/delete", methods=["POST"])
def api_scene_delete():
    body = request.get_json(silent=True) or {}
    if body.get("confirm") is not True:
        return jsonify(_enrich_error({
            "ok": False,
            "error": "Exclusão bloqueada por segurança: é obrigatório confirmar antes de apagar qualquer objeto.",
        })), 400
    data, code = bridge_request("/scene/delete", method="POST", payload=body, timeout=10.0)
    return jsonify(data), code


@app.route("/api/scene/camera/set", methods=["POST"])
def api_scene_camera_set():
    body = request.get_json(silent=True) or {}
    data, code = bridge_request("/scene/camera/set", method="POST", payload=body, timeout=10.0)
    return jsonify(data), code


@app.route("/api/scene/camera/look_at", methods=["POST"])
def api_scene_camera_look_at():
    body = request.get_json(silent=True) or {}
    data, code = bridge_request("/scene/camera/look_at", method="POST", payload=body, timeout=10.0)
    return jsonify(data), code


@app.route("/api/scene/timeline", methods=["POST"])
def api_scene_timeline():
    body = request.get_json(silent=True) or {}
    data, code = bridge_request("/scene/timeline", method="POST", payload=body, timeout=10.0)
    return jsonify(data), code


@app.route("/api/scene/save", methods=["POST"])
def api_scene_save():
    body = request.get_json(silent=True) or {}
    data, code = bridge_request("/scene/save", method="POST", payload=body, timeout=20.0)
    return jsonify(data), code


@app.route("/api/scene/undo", methods=["POST"])
def api_scene_undo():
    data, code = bridge_request("/op", method="POST", payload={"op": "ed.undo", "ctx": "EXEC_DEFAULT"}, timeout=10.0)
    if code == 200 and data.get("ok"):
        data["message"] = "Última mudança desfeita (Ctrl+Z)."
    return jsonify(data), code


@app.route("/api/scene/redo", methods=["POST"])
def api_scene_redo():
    data, code = bridge_request("/op", method="POST", payload={"op": "ed.redo", "ctx": "EXEC_DEFAULT"}, timeout=10.0)
    if code == 200 and data.get("ok"):
        data["message"] = "Mudança refeita (Ctrl+Shift+Z)."
    return jsonify(data), code


# ---------------------------------------------------------------------------
# Seletor de Animações (Actions) e Keyframes
# ---------------------------------------------------------------------------

@app.route("/api/scene/action/set", methods=["POST"])
def api_scene_action_set():
    body = request.get_json(silent=True) or {}
    data, code = bridge_request("/scene/action/set", method="POST", payload=body, timeout=15.0)
    return jsonify(data), code


@app.route("/api/scene/action/new", methods=["POST"])
def api_scene_action_new():
    body = request.get_json(silent=True) or {}
    data, code = bridge_request("/scene/action/new", method="POST", payload=body, timeout=10.0)
    return jsonify(data), code


@app.route("/api/scene/action/clear", methods=["POST"])
def api_scene_action_clear():
    body = request.get_json(silent=True) or {}
    data, code = bridge_request("/scene/action/clear", method="POST", payload=body, timeout=10.0)
    return jsonify(data), code


@app.route("/api/scene/action/delete", methods=["POST"])
def api_scene_action_delete():
    body = request.get_json(silent=True) or {}
    if body.get("confirm") is not True:
        return jsonify(_enrich_error({
            "ok": False,
            "error": "Exclusão bloqueada por segurança: é obrigatório confirmar antes de excluir uma animação.",
        })), 400
    data, code = bridge_request("/scene/action/delete", method="POST", payload=body, timeout=15.0)
    return jsonify(data), code


@app.route("/api/scene/action/purge_orphans", methods=["POST"])
def api_scene_action_purge_orphans():
    body = request.get_json(silent=True) or {}
    if body.get("confirm") is not True:
        return jsonify(_enrich_error({
            "ok": False,
            "error": "Limpeza bloqueada por segurança: é obrigatório confirmar antes de excluir animações órfãs.",
        })), 400
    data, code = bridge_request("/scene/action/purge_orphans", method="POST", payload=body, timeout=15.0)
    return jsonify(data), code


@app.route("/api/scene/tool", methods=["POST"])
def api_scene_tool():
    body = request.get_json(silent=True) or {}
    data, code = bridge_request("/scene/tool", method="POST", payload=body, timeout=20.0)
    return jsonify(data), code


@app.route("/api/scene/recipe", methods=["POST"])
def api_scene_recipe():
    body = request.get_json(silent=True) or {}
    data, code = bridge_request("/scene/recipe", method="POST", payload=body, timeout=180.0)
    if code == 200 and data.get("ok") and data.get("image_name"):
        data["image_url"] = f"/renders/{data['image_name']}"
    return jsonify(data), code


# ---------------------------------------------------------------------------
# Sequenciador de Animações NLA (v5)
# ---------------------------------------------------------------------------

@app.route("/api/scene/nla/build", methods=["POST"])
def api_scene_nla_build():
    body = request.get_json(silent=True) or {}
    data, code = bridge_request("/scene/nla/build", method="POST", payload=body, timeout=20.0)
    return jsonify(data), code


@app.route("/api/scene/nla/clear", methods=["POST"])
def api_scene_nla_clear():
    body = request.get_json(silent=True) or {}
    if body.get("confirm") is not True:
        return jsonify(_enrich_error({
            "ok": False,
            "error": "Limpeza bloqueada por segurança: é obrigatório confirmar antes de apagar as faixas NLA.",
        })), 400
    data, code = bridge_request("/scene/nla/clear", method="POST", payload=body, timeout=15.0)
    return jsonify(data), code


@app.route("/api/scene/nla/toggle", methods=["POST"])
def api_scene_nla_toggle():
    body = request.get_json(silent=True) or {}
    data, code = bridge_request("/scene/nla/toggle", method="POST", payload=body, timeout=10.0)
    return jsonify(data), code


# ---------------------------------------------------------------------------
# Módulo 2: Rig & Bones (v6)
# ---------------------------------------------------------------------------

@app.route("/api/scene/rig/mode", methods=["POST"])
def api_scene_rig_mode():
    body = request.get_json(silent=True) or {}
    data, code = bridge_request("/scene/rig/mode", method="POST", payload=body, timeout=10.0)
    return jsonify(data), code


@app.route("/api/scene/rig/xray", methods=["POST"])
def api_scene_rig_xray():
    body = request.get_json(silent=True) or {}
    data, code = bridge_request("/scene/rig/xray", method="POST", payload=body, timeout=10.0)
    return jsonify(data), code


@app.route("/api/scene/rig/bone/select", methods=["POST"])
def api_scene_rig_bone_select():
    body = request.get_json(silent=True) or {}
    data, code = bridge_request("/scene/rig/bone/select", method="POST", payload=body, timeout=10.0)
    return jsonify(data), code


@app.route("/api/scene/rig/bone/transform", methods=["POST"])
def api_scene_rig_bone_transform():
    body = request.get_json(silent=True) or {}
    data, code = bridge_request("/scene/rig/bone/transform", method="POST", payload=body, timeout=10.0)
    return jsonify(data), code


@app.route("/api/scene/rig/bone/reset", methods=["POST"])
def api_scene_rig_bone_reset():
    body = request.get_json(silent=True) or {}
    data, code = bridge_request("/scene/rig/bone/reset", method="POST", payload=body, timeout=10.0)
    return jsonify(data), code


@app.route("/api/scene/rig/pose/reset_all", methods=["POST"])
def api_scene_rig_pose_reset_all():
    body = request.get_json(silent=True) or {}
    if body.get("confirm") is not True:
        return jsonify(_enrich_error({
            "ok": False,
            "error": "Reset bloqueado por segurança: é obrigatório confirmar antes de zerar a pose completa de todos os ossos.",
        })), 400
    data, code = bridge_request("/scene/rig/pose/reset_all", method="POST", payload=body, timeout=15.0)
    return jsonify(data), code


@app.route("/api/scene/rig/pose/keyframe", methods=["POST"])
def api_scene_rig_pose_keyframe():
    body = request.get_json(silent=True) or {}
    data, code = bridge_request("/scene/rig/pose/keyframe", method="POST", payload=body, timeout=15.0)
    return jsonify(data), code


# ---------------------------------------------------------------------------
# Módulo 3: Material & Textura Avançado (v7)
# ---------------------------------------------------------------------------

@app.route("/api/scene/material/shading", methods=["POST"])
def api_scene_mat_shading():
    body = request.get_json(silent=True) or {}
    data, code = bridge_request("/scene/material/shading", method="POST", payload=body, timeout=10.0)
    return jsonify(data), code


@app.route("/api/scene/material/assign", methods=["POST"])
def api_scene_mat_assign():
    body = request.get_json(silent=True) or {}
    data, code = bridge_request("/scene/material/assign", method="POST", payload=body, timeout=10.0)
    return jsonify(data), code


@app.route("/api/scene/material/update", methods=["POST"])
def api_scene_mat_update():
    body = request.get_json(silent=True) or {}
    data, code = bridge_request("/scene/material/update", method="POST", payload=body, timeout=15.0)
    return jsonify(data), code


@app.route("/api/scene/material/preset", methods=["POST"])
def api_scene_mat_preset():
    body = request.get_json(silent=True) or {}
    data, code = bridge_request("/scene/material/preset", method="POST", payload=body, timeout=15.0)
    return jsonify(data), code


@app.route("/api/scene/material/texture", methods=["POST"])
def api_scene_mat_texture():
    body = request.get_json(silent=True) or {}
    data, code = bridge_request("/scene/material/texture", method="POST", payload=body, timeout=20.0)
    return jsonify(data), code


@app.route("/api/scene/material/delete", methods=["POST"])
def api_scene_mat_delete():
    body = request.get_json(silent=True) or {}
    if body.get("confirm") is not True:
        return jsonify(_enrich_error({
            "ok": False,
            "error": "Exclusão bloqueada por segurança: é obrigatório confirmar antes de excluir um material.",
        })), 400
    data, code = bridge_request("/scene/material/delete", method="POST", payload=body, timeout=15.0)
    return jsonify(data), code


# ---------------------------------------------------------------------------
# Módulo 4: Catálogo Universal (2.460 Operadores + 83 Modificadores + Atalhos)
# ---------------------------------------------------------------------------

@app.route("/api/catalog/ops")
def api_catalog_ops():
    q = urllib.parse.quote(request.args.get("q", ""))
    mod = urllib.parse.quote(request.args.get("module", ""))
    limit = request.args.get("limit", "60")
    data, code = bridge_request(f"/catalog/ops?q={q}&module={mod}&limit={limit}", timeout=15.0)
    return jsonify(data), code


@app.route("/api/catalog/op_params")
def api_catalog_op_params():
    op = urllib.parse.quote(request.args.get("op", ""))
    data, code = bridge_request(f"/catalog/op_params?op={op}", timeout=10.0)
    return jsonify(data), code


@app.route("/api/catalog/modifiers")
def api_catalog_modifiers():
    q = urllib.parse.quote(request.args.get("q", ""))
    data, code = bridge_request(f"/catalog/modifiers?q={q}", timeout=10.0)
    return jsonify(data), code


@app.route("/api/catalog/modifier/add", methods=["POST"])
def api_catalog_modifier_add():
    body = request.get_json(silent=True) or {}
    data, code = bridge_request("/catalog/modifier/add", method="POST", payload=body, timeout=15.0)
    return jsonify(data), code


@app.route("/api/catalog/modifier/manage", methods=["POST"])
def api_catalog_modifier_manage():
    body = request.get_json(silent=True) or {}
    act = (body.get("action") or "").lower()
    if act in ("remove", "apply") and body.get("confirm") is not True:
        return jsonify(_enrich_error({
            "ok": False,
            "error": "Ação bloqueada por segurança: é obrigatório confirmar antes de aplicar ou remover um modificador.",
        })), 400
    data, code = bridge_request("/catalog/modifier/manage", method="POST", payload=body, timeout=15.0)
    return jsonify(data), code


@app.route("/api/catalog/shortcuts")
def api_catalog_shortcuts():
    q = urllib.parse.quote(request.args.get("q", ""))
    limit = request.args.get("limit", "80")
    data, code = bridge_request(f"/catalog/shortcuts?q={q}&limit={limit}", timeout=15.0)
    return jsonify(data), code


@app.route("/api/scene/keyframe/insert", methods=["POST"])
def api_scene_keyframe_insert():
    body = request.get_json(silent=True) or {}
    data, code = bridge_request("/scene/keyframe/insert", method="POST", payload=body, timeout=15.0)
    return jsonify(data), code


@app.route("/api/scene/keyframe/delete", methods=["POST"])
def api_scene_keyframe_delete():
    body = request.get_json(silent=True) or {}
    if body.get("confirm") is not True:
        return jsonify(_enrich_error({
            "ok": False,
            "error": "Exclusão bloqueada por segurança: é obrigatório confirmar antes de apagar keyframes.",
        })), 400
    data, code = bridge_request("/scene/keyframe/delete", method="POST", payload=body, timeout=15.0)
    return jsonify(data), code


@app.route("/api/scene/keyframe/jump", methods=["POST"])
def api_scene_keyframe_jump():
    body = request.get_json(silent=True) or {}
    data, code = bridge_request("/scene/keyframe/jump", method="POST", payload=body, timeout=10.0)
    return jsonify(data), code


# ---------------------------------------------------------------------------
# Importar / Exportar dedicado + Histórico (Item 7)
# ---------------------------------------------------------------------------

IMPORT_EXT_MAP = {
    ".fbx": "wm.fbx_import",
    ".glb": "import_scene.gltf",
    ".gltf": "import_scene.gltf",
    ".obj": "wm.obj_import",
    ".usd": "wm.usd_import",
    ".usda": "wm.usd_import",
    ".usdc": "wm.usd_import",
    ".usdz": "wm.usd_import",
    ".stl": "wm.stl_import",
    ".ply": "wm.ply_import",
    ".abc": "wm.alembic_import",
    ".svg": "import_curve.svg",
    ".bvh": "import_anim.bvh",
}

EXPORT_FMT_MAP = {
    "glb": "export_scene.gltf",
    "gltf": "export_scene.gltf",
    "fbx": "export_scene.fbx",
    "obj": "wm.obj_export",
    "stl": "wm.stl_export",
    "usd": "wm.usd_export",
}


@app.route("/api/io/history")
def api_io_history():
    return jsonify({"ok": True, "history": _load_io_history()})


@app.route("/api/io/import", methods=["POST"])
def api_io_import():
    body = request.get_json(silent=True) or {}
    filepath = (body.get("filepath") or "").strip().strip('"')
    if not filepath:
        return jsonify(_enrich_error({"ok": False, "error": "Informe o caminho do arquivo para importar (ex: D:\\modelos\\sapo.fbx)."})), 400
    if not os.path.isfile(filepath):
        return jsonify(_enrich_error({"ok": False, "error": f"O arquivo não foi encontrado em {filepath}. Confira o caminho ou escolha na aba DIR."})), 404

    ext = os.path.splitext(filepath)[1].lower()
    op_id = IMPORT_EXT_MAP.get(ext)
    if not op_id:
        return jsonify(_enrich_error({"ok": False, "error": f"Formato '{ext}' não suportado para importação direta. Use FBX, GLB, GLTF, OBJ, USD ou STL."})), 400

    data, code = bridge_request("/op", method="POST", payload={
        "op": op_id,
        "ctx": "EXEC_DEFAULT",
        "props": {"filepath": filepath},
    }, timeout=60.0)

    ok = (code == 200 and bool(data.get("ok")))
    hist = _append_io_history("IMPORT", ext.lstrip("."), filepath, mode="Live", ok=ok, note=data.get("message") or data.get("friendly_error") or "")
    data["history"] = hist
    if ok:
        data["message"] = f"Arquivo importado com sucesso: {os.path.basename(filepath)} ({filepath})."
    return jsonify(data), code


@app.route("/api/io/export", methods=["POST"])
def api_io_export():
    body = request.get_json(silent=True) or {}
    fmt = (body.get("format") or "glb").lower().strip().lstrip(".")
    out_path = (body.get("filepath") or "").strip().strip('"')

    op_id = EXPORT_FMT_MAP.get(fmt)
    if not op_id:
        return jsonify(_enrich_error({"ok": False, "error": f"Formato '{fmt}' não suportado. Use GLB, FBX, OBJ, STL ou USD."})), 400

    if not out_path:
        stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        out_path = os.path.join(EXPORTS_DIR, f"cena_{stamp}.{fmt}")
    else:
        if not out_path.lower().endswith("." + fmt):
            out_path = out_path + "." + fmt
        folder = os.path.dirname(out_path)
        if folder:
            os.makedirs(folder, exist_ok=True)

    data, code = bridge_request("/op", method="POST", payload={
        "op": op_id,
        "ctx": "EXEC_DEFAULT",
        "props": {"filepath": out_path},
    }, timeout=90.0)

    ok = (code == 200 and bool(data.get("ok")))
    hist = _append_io_history("EXPORT", fmt, out_path, mode="Live", ok=ok, note=data.get("message") or data.get("friendly_error") or "")
    data["history"] = hist
    data["output_path"] = out_path
    if ok:
        data["message"] = f"Cena exportada em {fmt.upper()} para {out_path}."
    return jsonify(data), code


# ---------------------------------------------------------------------------
# Rotas do Blender Live (Status, Launcher, Menus, Operadores, Python)
# ---------------------------------------------------------------------------

@app.route("/api/blender/status")
def api_blender_status():
    data, code = bridge_request("/health", timeout=2.0)
    if code == 200 and data.get("ok"):
        data["blender_exe"] = BLENDER_EXE
        data["window_open"] = True
        return jsonify(data)
    return jsonify({
        "ok": True,
        "connected": False,
        "window_open": blender_janela_aberta(),
        "blender_exe": BLENDER_EXE,
        "blender_exists": os.path.isfile(BLENDER_EXE),
        "message": "Blender não conectado à ponte Live (:5051).",
    })


@app.route("/api/blender/launch", methods=["POST", "GET"])
def api_blender_launch():
    body = request.get_json(silent=True) or {}
    blend_file = (body.get("filepath") or request.args.get("filepath") or "").strip().strip('"')

    if not os.path.isfile(BLENDER_EXE):
        return jsonify(_enrich_error({"ok": False, "error": f"Blender não encontrado em: {BLENDER_EXE}"})), 404

    if blend_file and not os.path.isfile(blend_file):
        return jsonify(_enrich_error({"ok": False, "error": f"O arquivo não foi encontrado em {blend_file}."})), 404

    health, hcode = bridge_request("/health", timeout=1.0)
    if hcode == 200 and health.get("ok"):
        if blend_file:
            res, code = bridge_request("/op", method="POST", payload={
                "op": "wm.open_mainfile",
                "ctx": "EXEC_DEFAULT",
                "props": {"filepath": blend_file},
            })
            focar_janela("Blender")
            return jsonify(res), code
        focar_janela("Blender")
        return jsonify({
            "ok": True,
            "already_running": True,
            "message": "Blender já está aberto e conectado ao MuseControl!",
            "state": health,
        })

    cmd = [BLENDER_EXE]
    if blend_file:
        cmd.append(blend_file)
    cmd.extend(["--python", BRIDGE_SCRIPT])

    try:
        subprocess.Popen(cmd, cwd=BASE_DIR)
    except Exception as e:
        return jsonify(_enrich_error({"ok": False, "error": f"Falha ao iniciar Blender: {e}"})), 500

    connected_state = None
    deadline = time.time() + 14.0
    while time.time() < deadline:
        time.sleep(0.4)
        st, sc = bridge_request("/health", timeout=1.0)
        if sc == 200 and st.get("ok"):
            connected_state = st
            break

    if connected_state:
        return jsonify({
            "ok": True,
            "connected": True,
            "message": f"Blender {connected_state.get('version', '')} aberto e conectado à ponte MuseControl!",
            "state": connected_state,
        })

    return jsonify({
        "ok": True,
        "connected": False,
        "message": "Blender iniciado! Aguarde alguns segundos e clique em Atualizar Status caso ainda esteja carregando.",
    })


@app.route("/api/blender/focus", methods=["POST", "GET"])
def api_blender_focus():
    if focar_janela("Blender"):
        return jsonify({"ok": True, "message": "Janela do Blender trazida para frente."})
    return jsonify(_enrich_error({"ok": False, "error": "Nenhuma janela do Blender aberta foi encontrada no Windows."})), 404


@app.route("/api/blender/menu/<menu_id>")
def api_blender_menu(menu_id):
    depth = request.args.get("depth", "2")
    data, code = bridge_request(f"/menu/{urllib.parse.quote(menu_id)}?depth={depth}", timeout=8.0)
    if code == 200 and data.get("ok"):
        return jsonify(data)
    if menu_id == "TOPBAR_MT_file":
        return jsonify({"ok": True, "connected": False, "menu": STATIC_FILE_MENU})
    return jsonify(data), code


@app.route("/api/blender/menus")
def api_blender_menus():
    q = request.args.get("q", "")
    data, code = bridge_request(f"/menus/list?q={urllib.parse.quote(q)}", timeout=8.0)
    return jsonify(data), code


@app.route("/api/blender/op", methods=["POST"])
def api_blender_op():
    payload = request.get_json(silent=True) or {}
    should_focus = bool(payload.pop("focus_window", False))
    data, code = bridge_request("/op", method="POST", payload=payload, timeout=30.0)
    if code == 200 and should_focus:
        focar_janela("Blender")
    return jsonify(data), code


@app.route("/api/blender/prop_toggle", methods=["POST"])
def api_blender_prop_toggle():
    payload = request.get_json(silent=True) or {}
    data, code = bridge_request("/prop_toggle", method="POST", payload=payload, timeout=10.0)
    return jsonify(data), code


@app.route("/api/blender/exec_py", methods=["POST"])
def api_blender_exec_py():
    payload = request.get_json(silent=True) or {}
    data, code = bridge_request("/exec_py", method="POST", payload=payload, timeout=30.0)
    return jsonify(data), code


# ---------------------------------------------------------------------------
# Rotas do Blender Headless (CLI: blender -b) - funciona com Blender FECHADO
# ---------------------------------------------------------------------------

def _run_blender_cli(args, timeout=120):
    if not os.path.isfile(BLENDER_EXE):
        return _enrich_error({"ok": False, "error": f"Blender não encontrado em: {BLENDER_EXE}"})
    cmd = [BLENDER_EXE, "-b"] + args
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            cwd=BASE_DIR,
        )
        return _enrich_error({
            "ok": proc.returncode == 0,
            "returncode": proc.returncode,
            "elapsed_sec": round(time.perf_counter() - t0, 2),
            "cmd": cmd,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
        })
    except subprocess.TimeoutExpired:
        return _enrich_error({"ok": False, "error": f"O comando blender -b ultrapassou o tempo limite de {timeout}s."})
    except Exception as e:
        return _enrich_error({"ok": False, "error": str(e)})


@app.route("/api/blender/cli/inspect", methods=["POST"])
def api_blender_cli_inspect():
    body = request.get_json(silent=True) or {}
    filepath = (body.get("filepath") or "").strip().strip('"')

    expr = (
        "import bpy, json; "
        "sc = bpy.context.scene; "
        "info = {"
        "'version': bpy.app.version_string, "
        "'filepath': bpy.data.filepath, "
        "'scene': sc.name, "
        "'render_engine': sc.render.engine, "
        "'resolution': [sc.render.resolution_x, sc.render.resolution_y], "
        "'frame_range': [sc.frame_start, sc.frame_end, sc.frame_current], "
        "'objects': [{'name': o.name, 'type': o.type} for o in bpy.data.objects], "
        "'materials': [m.name for m in bpy.data.materials], "
        "'collections': [c.name for c in bpy.data.collections]"
        "}; "
        "print('__MUSE_JSON__' + json.dumps(info, ensure_ascii=False))"
    )
    args = []
    if filepath:
        if not os.path.isfile(filepath):
            return jsonify(_enrich_error({"ok": False, "error": f"O arquivo não foi encontrado em {filepath}."})), 404
        args.append(filepath)
    args.extend(["--python-expr", expr])

    res = _run_blender_cli(args, timeout=60)
    if res.get("ok"):
        for line in res.get("stdout", "").splitlines():
            if line.startswith("__MUSE_JSON__"):
                try:
                    res["info"] = json.loads(line[len("__MUSE_JSON__"):])
                    objs = len(res["info"].get("objects", []))
                    res["message"] = f"Inspeção (-b) concluída em {res.get('elapsed_sec')}s: cena '{res['info'].get('scene')}' com {objs} objetos."
                except Exception:
                    pass
    return jsonify(res)


@app.route("/api/blender/cli/render", methods=["POST"])
def api_blender_cli_render():
    body = request.get_json(silent=True) or {}
    filepath = (body.get("filepath") or "").strip().strip('"')
    frame = int(body.get("frame", 1))

    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    prefix = f"render_cli_{stamp}_"
    out_pattern = os.path.join(RENDERS_DIR, prefix + "####")

    args = []
    if filepath:
        if not os.path.isfile(filepath):
            return jsonify(_enrich_error({"ok": False, "error": f"O arquivo .blend não foi encontrado em {filepath}."})), 404
        args.append(filepath)
    args.extend(["-o", out_pattern, "-F", "PNG", "-f", str(frame)])

    res = _run_blender_cli(args, timeout=180)
    expected_file = f"{prefix}{frame:04d}.png"
    full_out = os.path.join(RENDERS_DIR, expected_file)
    if os.path.isfile(full_out):
        res["image_path"] = full_out
        res["image_url"] = f"/renders/{expected_file}"
        res["message"] = f"Render headless concluído em {res.get('elapsed_sec')}s e salvo em {full_out}."
    return jsonify(res)


@app.route("/api/blender/cli/export", methods=["POST"])
def api_blender_cli_export():
    body = request.get_json(silent=True) or {}
    filepath = (body.get("filepath") or "").strip().strip('"')
    fmt = (body.get("format") or "glb").lower().strip().lstrip(".")
    out_path = (body.get("output") or "").strip().strip('"')

    if filepath and not os.path.isfile(filepath):
        return jsonify(_enrich_error({"ok": False, "error": f"O arquivo .blend não foi encontrado em {filepath}."})), 404

    if not out_path:
        stem = os.path.splitext(os.path.basename(filepath))[0] if filepath else "cena_padrao"
        stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        out_path = os.path.join(EXPORTS_DIR, f"{stem}_{stamp}.{fmt}")

    safe_out = out_path.replace("\\", "\\\\").replace("'", "\\'")
    if fmt in ("glb", "gltf"):
        op_call = f"bpy.ops.export_scene.gltf(filepath='{safe_out}')"
    elif fmt == "fbx":
        op_call = f"bpy.ops.export_scene.fbx(filepath='{safe_out}')"
    elif fmt == "obj":
        op_call = f"bpy.ops.wm.obj_export(filepath='{safe_out}')"
    elif fmt == "stl":
        op_call = f"bpy.ops.wm.stl_export(filepath='{safe_out}')"
    elif fmt == "usd":
        op_call = f"bpy.ops.wm.usd_export(filepath='{safe_out}')"
    else:
        return jsonify(_enrich_error({"ok": False, "error": f"Formato não suportado: {fmt}"})), 400

    args = []
    if filepath:
        args.append(filepath)
    args.extend(["--python-expr", f"import bpy; {op_call}; print('EXPORTED_OK')"])

    res = _run_blender_cli(args, timeout=120)
    res["output_path"] = out_path
    res["message"] = f"Exportado em {fmt.upper()} para {out_path} ({res.get('elapsed_sec')}s)." if res.get("ok") else "Falha ao exportar via blender -b."
    res["history"] = _append_io_history("EXPORT", fmt, out_path, mode="Headless (-b)", ok=bool(res.get("ok")), note=res["message"])
    return jsonify(res)


@app.route("/api/blender/cli/exec_py", methods=["POST"])
def api_blender_cli_exec_py():
    body = request.get_json(silent=True) or {}
    filepath = (body.get("filepath") or "").strip().strip('"')
    code = body.get("code") or ""
    if not code.strip():
        return jsonify(_enrich_error({"ok": False, "error": "O campo de código Python está vazio."})), 400

    args = []
    if filepath:
        if not os.path.isfile(filepath):
            return jsonify(_enrich_error({"ok": False, "error": f"O arquivo .blend não foi encontrado em {filepath}."})), 404
        args.append(filepath)
    args.extend(["--python-expr", code])

    res = _run_blender_cli(args, timeout=120)
    if res.get("ok"):
        res["message"] = f"Script Python em blender -b concluído em {res.get('elapsed_sec')}s."
    return jsonify(res)


# ---------------------------------------------------------------------------
# Explorador estilo MS-DOS DIR
# ---------------------------------------------------------------------------

def _listar_drives():
    drives = []
    for letra in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
        p = f"{letra}:\\"
        if os.path.exists(p):
            drives.append(p)
    return drives


@app.route("/api/dir")
def api_dir():
    req_path = request.args.get("path") or BASE_DIR
    req_path = os.path.abspath(req_path)

    if not os.path.isdir(req_path):
        return jsonify(_enrich_error({"ok": False, "error": f"A pasta não foi encontrada em {req_path}."})), 404

    parent = os.path.dirname(req_path)
    if parent == req_path:
        parent = None

    entries = []
    try:
        with os.scandir(req_path) as it:
            for entry in it:
                try:
                    st = entry.stat()
                    is_dir = entry.is_dir()
                    ext = "" if is_dir else os.path.splitext(entry.name)[1].lower()
                    entries.append({
                        "name": entry.name,
                        "path": entry.path,
                        "is_dir": is_dir,
                        "size": 0 if is_dir else st.st_size,
                        "modified": datetime.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M"),
                        "ext": ext,
                        "import_op": IMPORT_EXT_MAP.get(ext),
                    })
                except PermissionError:
                    continue
    except PermissionError:
        return jsonify(_enrich_error({"ok": False, "error": f"Sem permissão para ler a pasta {req_path}."})), 403

    entries.sort(key=lambda e: (not e["is_dir"], e["name"].lower()))
    home = os.path.expanduser("~")
    shortcuts = [
        {"label": "MuseControl", "path": BASE_DIR},
        {"label": "Renders", "path": RENDERS_DIR},
        {"label": "Exports", "path": EXPORTS_DIR},
        {"label": "Usuário", "path": home},
        {"label": "Desktop", "path": os.path.join(home, "Desktop")},
        {"label": "Documents", "path": os.path.join(home, "Documents")},
        {"label": "Downloads", "path": os.path.join(home, "Downloads")},
    ]
    shortcuts = [s for s in shortcuts if os.path.isdir(s["path"])]

    return jsonify({
        "ok": True,
        "path": req_path,
        "parent": parent,
        "drives": _listar_drives(),
        "shortcuts": shortcuts,
        "entries": entries,
    })


@app.route("/api/open_path", methods=["POST"])
def api_open_path():
    body = request.get_json(silent=True) or {}
    target = (body.get("path") or "").strip()
    if not target or not os.path.exists(target):
        return jsonify(_enrich_error({"ok": False, "error": f"O caminho não foi encontrado em {target}."})), 404
    try:
        os.startfile(target)
        return jsonify({"ok": True, "message": f"Aberto no Windows: {target}"})
    except Exception as e:
        return jsonify(_enrich_error({"ok": False, "error": str(e)})), 500


# ---------------------------------------------------------------------------
# Rotas legadas (compatibilidade)
# ---------------------------------------------------------------------------

@app.route("/abrir_pasta_projetos")
def abrir_pasta():
    os.startfile(BASE_DIR)
    return jsonify({"status": f"Pasta aberta: {BASE_DIR}"})


@app.route("/blender_abrir_projeto")
def blender_menu_abrir():
    data, code = bridge_request("/op", method="POST", payload={"op": "wm.open_mainfile", "ctx": "INVOKE_DEFAULT"})
    if code == 200 and data.get("ok"):
        focar_janela("Blender")
        return jsonify({"status": data.get("message", "Menu Abrir acionado via Live Bridge")})
    if focar_janela("Blender") and pyautogui is not None:
        pyautogui.hotkey("ctrl", "o")
        return jsonify({"status": "Menu Abrir acionado no Blender (Ctrl+O)"})
    return jsonify({"status": "Blender não está aberto"}), 404


@app.route("/blender_cli_render")
def blender_cli_legacy():
    res = _run_blender_cli(["--version"], timeout=15)
    if res.get("ok"):
        first_line = res.get("stdout", "").splitlines()[0] if res.get("stdout") else "Blender OK"
        return jsonify({"status": f"Blender CLI pronto: {first_line}"})
    return jsonify({"status": res.get("friendly_error") or res.get("error", "Erro no Blender CLI")}), 500


if __name__ == "__main__":
    print("=" * 60)
    print(f"  MuseControl v2 - Ponte HTML <-> Windows & Blender")
    print(f"  Painel Web : http://127.0.0.1:{SERVER_PORT}/")
    print(f"  Blender    : {BLENDER_EXE}")
    print(f"  Live Bridge: {BLENDER_BRIDGE_URL}")
    print("=" * 60)
    app.run(host="127.0.0.1", port=SERVER_PORT, debug=False, threaded=True)
