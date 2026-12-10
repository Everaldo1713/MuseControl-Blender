r"""
MuseControl - Ponte Interna do Blender (Live Bridge v2)
Iniciada automaticamente quando o Blender é aberto pelo MuseControl:
    blender.exe --python D:\MuseControl\blender_bridge.py

Escuta comandos JSON em http://127.0.0.1:5051 e executa operadores reais (bpy.ops.*),
captura da viewport, seleção/transformação de objetos, câmeras, timeline e render
na thread principal do Blender via bpy.app.timers (persistent=True).
"""

import bpy
import math
import json
import os
import io
import time
import queue
import threading
import traceback
import contextlib
from mathutils import Vector, Euler
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

PORT = int(os.environ.get("MUSECONTROL_BLENDER_PORT", "5051"))
HOST = "127.0.0.1"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
RENDERS_DIR = os.path.join(BASE_DIR, "renders")
os.makedirs(RENDERS_DIR, exist_ok=True)

_cmd_queue = queue.Queue()
_save_tracker = {"clean": False, "saved_at": None, "filepath": ""}


def _mark_dirty():
    _save_tracker["clean"] = False

TYPE_LABELS_PT = {
    "MESH": "Malha",
    "CAMERA": "Câmera",
    "LIGHT": "Luz",
    "ARMATURE": "Armação",
    "EMPTY": "Vazio",
    "CURVE": "Curva",
    "SURFACE": "Superfície",
    "META": "Metaball",
    "FONT": "Texto",
    "GPENCIL": "Grease Pencil",
    "GREASEPENCIL": "Grease Pencil",
    "LATTICE": "Lattice",
    "SPEAKER": "Som",
    "LIGHT_PROBE": "Light Probe",
    "VOLUME": "Volume",
    "POINTCLOUD": "Nuvem de Pontos",
}


# ---------------------------------------------------------------------------
# Utilitários de contexto e estado do Blender
# ---------------------------------------------------------------------------

def _get_recent_files():
    path = bpy.utils.user_resource("CONFIG", path="recent-files.txt")
    if not path or not os.path.isfile(path):
        return []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            lines = [ln.strip() for ln in f if ln.strip()]
        return lines[:20]
    except Exception:
        return []


def _find_override_context(preferred_area="VIEW_3D"):
    wm = bpy.context.window_manager
    if not wm or not wm.windows:
        return {}
    win = wm.windows[0]
    screen = win.screen
    chosen_area = None
    for area in screen.areas:
        if area.type == preferred_area:
            chosen_area = area
            break
    if chosen_area is None and screen.areas:
        for area in screen.areas:
            if area.type == "VIEW_3D":
                chosen_area = area
                break
        if chosen_area is None:
            chosen_area = screen.areas[0]

    override = {"window": win, "screen": screen}
    if chosen_area is not None:
        override["area"] = chosen_area
        for region in chosen_area.regions:
            if region.type == "WINDOW":
                override["region"] = region
                break
    return override


def _serialize_object(obj, view_layer):
    try:
        hidden_view = bool(obj.hide_get(view_layer=view_layer)) or bool(obj.hide_viewport)
    except Exception:
        hidden_view = bool(obj.hide_viewport)

    try:
        is_selected = bool(obj.select_get(view_layer=view_layer))
    except Exception:
        is_selected = False

    active = view_layer.objects.active if view_layer else None
    rot_eul = obj.rotation_euler
    return {
        "name": obj.name,
        "type": obj.type,
        "type_pt": TYPE_LABELS_PT.get(obj.type, obj.type),
        "visible": not hidden_view,
        "hide_render": bool(obj.hide_render),
        "selected": is_selected,
        "active": bool(active is not None and active.name == obj.name),
        "location": [round(float(v), 4) for v in obj.location],
        "rotation_deg": [round(math.degrees(float(v)), 2) for v in (rot_eul.x, rot_eul.y, rot_eul.z)],
        "scale": [round(float(v), 4) for v in obj.scale],
        "collections": [c.name for c in obj.users_collection],
    }


def _get_blender_state():
    ctx = bpy.context
    scene = ctx.scene
    view_layer = ctx.view_layer
    active_obj = view_layer.objects.active if view_layer else None
    wm = ctx.window_manager
    screen = wm.windows[0].screen if (wm and wm.windows) else ctx.screen
    is_playing = bool(getattr(screen, "is_animation_playing", False)) if screen else False

    objects_info = []
    if view_layer:
        for o in view_layer.objects:
            objects_info.append(_serialize_object(o, view_layer))
    else:
        for o in bpy.data.objects:
            objects_info.append(_serialize_object(o, None))

    active_cam = scene.camera.name if (scene and scene.camera) else None
    cameras = [o["name"] for o in objects_info if o["type"] == "CAMERA"]
    armatures = [o["name"] for o in objects_info if o["type"] == "ARMATURE"]
    anim_summary = _get_animation_summary(active_obj)
    nla_summary = _get_nla_summary(active_obj)
    rig_summary = _get_rig_summary(active_obj)
    mat_summary = _get_material_summary(active_obj)
    active_mods = _get_active_modifiers(active_obj)

    is_dirty_effective = False if (_save_tracker["clean"] and bpy.data.filepath == _save_tracker["filepath"] and bpy.data.is_saved) else bool(bpy.data.is_dirty)

    return {
        "ok": True,
        "connected": True,
        "version": bpy.app.version_string,
        "filepath": bpy.data.filepath or "",
        "filename": os.path.basename(bpy.data.filepath) if bpy.data.filepath else "(Sem título)",
        "is_saved": bool(bpy.data.is_saved),
        "is_dirty": is_dirty_effective,
        "last_saved_at": _save_tracker["saved_at"],
        "scene": scene.name if scene else "",
        "mode": getattr(ctx, "mode", "OBJECT"),
        "active_object": active_obj.name if active_obj else None,
        "active_object_info": _serialize_object(active_obj, view_layer) if active_obj else None,
        "object_count": len(objects_info),
        "objects": [o["name"] for o in objects_info[:100]],
        "objects_detail": objects_info,
        "cameras": cameras,
        "armatures": armatures,
        "active_camera": active_cam,
        "collections": [c.name for c in bpy.data.collections[:50]],
        "frame_current": scene.frame_current if scene else 1,
        "frame_start": scene.frame_start if scene else 1,
        "frame_end": scene.frame_end if scene else 250,
        "fps": scene.render.fps if scene else 24,
        "is_playing": is_playing,
        "render_engine": scene.render.engine if scene else "",
        "use_autopack": bool(bpy.data.use_autopack),
        "recent_files": _get_recent_files(),
        "animation": anim_summary,
        "nla": nla_summary,
        "rig": rig_summary,
        "materials": mat_summary,
        "active_modifiers": active_mods,
    }


def _push_undo(msg):
    _mark_dirty()
    try:
        bpy.ops.ed.undo_push(message=msg)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Novos recursos MuseControl: Viewport, Foto da Câmera, Objetos, Transform, Câmera, Timeline, Render
# ---------------------------------------------------------------------------

def _capture_viewport(payload):
    """Captura foto da viewport 3D (OpenGL) OU foto real pela câmera ativa (preview rápido)."""
    scene = bpy.context.scene
    width = int(payload.get("width", 640))
    height = int(payload.get("height", 360))
    use_camera = bool(payload.get("use_camera", False))

    if use_camera and not scene.camera:
        return {
            "ok": False,
            "error": "A cena não tem nenhuma câmera ativa. Adicione ou selecione uma câmera antes de tirar a Foto da Câmera.",
        }

    image_name = "camera_latest.png" if use_camera else "viewport_latest.png"
    out_file = os.path.join(RENDERS_DIR, image_name)

    r = scene.render
    old_path = r.filepath
    old_fmt = r.image_settings.file_format
    old_rx = r.resolution_x
    old_ry = r.resolution_y
    old_pct = r.resolution_percentage
    old_eevee_samples = getattr(getattr(scene, "eevee", None), "taa_render_samples", None)
    old_cycles_samples = getattr(getattr(scene, "cycles", None), "samples", None)
    was_clean = _save_tracker["clean"]

    t0 = time.perf_counter()
    method_used = "camera_preview_render" if use_camera else "opengl_viewport"
    try:
        r.filepath = out_file
        r.image_settings.file_format = "PNG"
        r.resolution_x = max(160, min(width, 1920))
        r.resolution_y = max(90, min(height, 1080))
        r.resolution_percentage = 100

        if use_camera:
            # Render preview direto pela câmera ativa: garante 100% o enquadramento real da câmera!
            if old_eevee_samples is not None:
                scene.eevee.taa_render_samples = min(old_eevee_samples, 8)
            if old_cycles_samples is not None:
                scene.cycles.samples = min(old_cycles_samples, 16)
            bpy.ops.render.render(write_still=True)
        else:
            override = _find_override_context("VIEW_3D")
            if override and override.get("area") and override["area"].type == "VIEW_3D":
                with bpy.context.temp_override(**override):
                    bpy.ops.render.opengl(write_still=True, view_context=True)
            else:
                method_used = "render_fallback"
                bpy.ops.render.render(write_still=True)

        elapsed = round(time.perf_counter() - t0, 2)
        if not os.path.isfile(out_file):
            return {
                "ok": False,
                "error": "Não foi possível gerar a imagem. Verifique se existe uma câmera/viewport aberta no Blender.",
            }

        cam_name = scene.camera.name if scene.camera else ""
        msg = (
            f"Foto da câmera '{cam_name}' capturada em {elapsed}s ({r.resolution_x}x{r.resolution_y})."
            if use_camera
            else f"Foto da viewport capturada em {elapsed}s ({r.resolution_x}x{r.resolution_y})."
        )
        return {
            "ok": True,
            "use_camera": use_camera,
            "camera": cam_name if use_camera else None,
            "image_path": out_file,
            "image_name": image_name,
            "width": r.resolution_x,
            "height": r.resolution_y,
            "elapsed_sec": elapsed,
            "method": method_used,
            "message": msg,
            "state": _get_blender_state(),
        }
    except Exception as e:
        return {
            "ok": False,
            "error": f"Erro ao capturar {'foto da câmera' if use_camera else 'foto da viewport'}: {e}",
            "traceback": traceback.format_exc(),
        }
    finally:
        r.filepath = old_path
        r.image_settings.file_format = old_fmt
        r.resolution_x = old_rx
        r.resolution_y = old_ry
        r.resolution_percentage = old_pct
        if old_eevee_samples is not None:
            scene.eevee.taa_render_samples = old_eevee_samples
        if old_cycles_samples is not None:
            scene.cycles.samples = old_cycles_samples
        _save_tracker["clean"] = was_clean


def _render_live(payload):
    """Renderiza a cena atual aberta no Blender e devolve caminho, tempo e miniatura."""
    scene = bpy.context.scene
    if not scene.camera:
        return {
            "ok": False,
            "error": "A cena não tem nenhuma câmera ativa. Adicione ou selecione uma câmera antes de renderizar.",
        }

    scale_pct = payload.get("percentage")
    stamp = time.strftime("%Y%m%d_%H%M%S")
    filename = f"render_live_{stamp}.png"
    out_file = os.path.join(RENDERS_DIR, filename)

    r = scene.render
    old_path = r.filepath
    old_fmt = r.image_settings.file_format
    old_pct = r.resolution_percentage

    t0 = time.perf_counter()
    try:
        r.filepath = out_file
        r.image_settings.file_format = "PNG"
        if scale_pct is not None:
            r.resolution_percentage = max(10, min(int(scale_pct), 100))

        bpy.ops.render.render(write_still=True)
        elapsed = round(time.perf_counter() - t0, 2)
        if not os.path.isfile(out_file):
            return {"ok": False, "error": "O render terminou, mas a imagem não foi salva em disco."}

        w = int(r.resolution_x * r.resolution_percentage / 100)
        h = int(r.resolution_y * r.resolution_percentage / 100)
        return {
            "ok": True,
            "image_path": out_file,
            "image_name": filename,
            "elapsed_sec": elapsed,
            "width": w,
            "height": h,
            "engine": r.engine,
            "message": f"Render concluído em {elapsed}s ({w}x{h}) e salvo em {out_file}.",
            "state": _get_blender_state(),
        }
    except Exception as e:
        return {
            "ok": False,
            "error": f"Erro ao renderizar no Blender: {e}",
            "traceback": traceback.format_exc(),
        }
    finally:
        r.filepath = old_path
        r.image_settings.file_format = old_fmt
        r.resolution_percentage = old_pct


def _select_object(payload):
    name = (payload.get("name") or "").strip()
    add = bool(payload.get("add", False))
    obj = bpy.data.objects.get(name)
    if obj is None:
        return {"ok": False, "error": f"Objeto '{name}' não foi encontrado na cena."}

    view_layer = bpy.context.view_layer
    if not add:
        for o in view_layer.objects:
            try:
                o.select_set(False)
            except Exception:
                pass
    try:
        if obj.hide_viewport:
            obj.hide_viewport = False
        if obj.hide_get(view_layer=view_layer):
            obj.hide_set(False, view_layer=view_layer)
    except Exception:
        pass

    try:
        obj.select_set(True, view_layer=view_layer)
        view_layer.objects.active = obj
    except Exception as e:
        return {"ok": False, "error": f"Não foi possível selecionar '{name}': {e}"}

    _push_undo(f"Selecionar {name}")
    st = _get_blender_state()
    return {
        "ok": True,
        "object": _serialize_object(obj, view_layer),
        "message": f"Objeto '{name}' ({TYPE_LABELS_PT.get(obj.type, obj.type)}) selecionado.",
        "state": st,
    }


def _toggle_visibility(payload):
    name = (payload.get("name") or "").strip()
    obj = bpy.data.objects.get(name)
    if obj is None:
        return {"ok": False, "error": f"Objeto '{name}' não encontrado na cena."}

    view_layer = bpy.context.view_layer
    cur_hidden = bool(obj.hide_get(view_layer=view_layer)) or bool(obj.hide_viewport)
    new_hidden = not cur_hidden
    obj.hide_viewport = new_hidden
    try:
        obj.hide_set(new_hidden, view_layer=view_layer)
    except Exception:
        pass

    _push_undo(f"Visibilidade de {name}")
    status_txt = "escondido" if new_hidden else "visível"
    return {
        "ok": True,
        "name": name,
        "visible": not new_hidden,
        "message": f"Objeto '{name}' agora está {status_txt}.",
        "state": _get_blender_state(),
    }


def _transform_object(payload):
    name = (payload.get("name") or "").strip()
    view_layer = bpy.context.view_layer
    obj = bpy.data.objects.get(name) if name else (view_layer.objects.active if view_layer else None)
    if obj is None:
        return {"ok": False, "error": "Nenhum objeto selecionado. Clique em um objeto na lista primeiro."}

    if payload.get("reset_location"):
        obj.location = (0.0, 0.0, 0.0)
    elif "location" in payload and payload["location"] is not None:
        loc = payload["location"]
        obj.location = (float(loc[0]), float(loc[1]), float(loc[2]))

    if payload.get("reset_rotation"):
        obj.rotation_euler = (0.0, 0.0, 0.0)
    elif "rotation_deg" in payload and payload["rotation_deg"] is not None:
        rot = payload["rotation_deg"]
        obj.rotation_euler = (
            math.radians(float(rot[0])),
            math.radians(float(rot[1])),
            math.radians(float(rot[2])),
        )

    if payload.get("reset_scale"):
        obj.scale = (1.0, 1.0, 1.0)
    elif "scale" in payload and payload["scale"] is not None:
        sc = payload["scale"]
        obj.scale = (float(sc[0]), float(sc[1]), float(sc[2]))

    bpy.context.view_layer.update()
    _push_undo(f"Transformar {obj.name}")
    info = _serialize_object(obj, view_layer)
    loc = info["location"]
    rot = info["rotation_deg"]
    sc = info["scale"]
    return {
        "ok": True,
        "object": info,
        "message": (
            f"Objeto '{obj.name}' atualizado — "
            f"Pos: ({loc[0]}, {loc[1]}, {loc[2]}) | "
            f"Rot: ({rot[0]}°, {rot[1]}°, {rot[2]}°) | "
            f"Esc: ({sc[0]}, {sc[1]}, {sc[2]})."
        ),
        "state": _get_blender_state(),
    }


def _delete_object(payload):
    if payload.get("confirm") is not True:
        return {
            "ok": False,
            "error": "Exclusão bloqueada por segurança: é obrigatório confirmar antes de apagar qualquer objeto.",
        }
    name = (payload.get("name") or "").strip()
    obj = bpy.data.objects.get(name)
    if obj is None:
        return {"ok": False, "error": f"Objeto '{name}' não foi encontrado na cena."}

    bpy.data.objects.remove(obj, do_unlink=True)
    bpy.context.view_layer.update()
    _push_undo(f"Apagar {name}")
    return {
        "ok": True,
        "deleted": name,
        "message": f"Objeto '{name}' apagado com confirmação.",
        "state": _get_blender_state(),
    }


def _set_camera(payload):
    name = (payload.get("name") or "").strip()
    switch_view = bool(payload.get("switch_view", True))
    cam = bpy.data.objects.get(name)
    if cam is None or cam.type != "CAMERA":
        return {"ok": False, "error": f"Câmera '{name}' não encontrada na cena."}

    bpy.context.scene.camera = cam
    if switch_view:
        override = _find_override_context("VIEW_3D")
        area = override.get("area")
        if area and area.type == "VIEW_3D":
            r3d = getattr(area.spaces.active, "region_3d", None)
            if r3d:
                r3d.view_perspective = "CAMERA"

    _push_undo(f"Ativar câmera {name}")
    return {
        "ok": True,
        "active_camera": name,
        "message": f"Câmera ativa alterada para '{name}'.",
        "state": _get_blender_state(),
    }


def _camera_look_at(payload):
    scene = bpy.context.scene
    cam_name = (payload.get("camera") or "").strip()
    cam = bpy.data.objects.get(cam_name) if cam_name else scene.camera
    if cam is None or cam.type != "CAMERA":
        return {"ok": False, "error": "Nenhuma câmera ativa encontrada na cena para mirar."}

    target_name = (payload.get("target") or "").strip()
    view_layer = bpy.context.view_layer
    target = bpy.data.objects.get(target_name) if target_name else (view_layer.objects.active if view_layer else None)
    if target is None:
        return {"ok": False, "error": "Selecione um objeto na lista para a câmera olhar para ele."}
    if target.name == cam.name:
        return {"ok": False, "error": "O objeto selecionado é a própria câmera. Selecione outro objeto."}

    # Calcula o centro do bounding box do alvo no espaço do mundo
    if hasattr(target, "bound_box") and target.bound_box:
        corners = [target.matrix_world @ Vector(c) for c in target.bound_box]
        center = sum(corners, Vector((0.0, 0.0, 0.0))) / len(corners)
    else:
        center = target.matrix_world.translation.copy()

    cam_pos = cam.matrix_world.translation.copy()
    direction = center - cam_pos
    if direction.length < 1e-6:
        return {"ok": False, "error": f"A câmera '{cam.name}' está na mesma posição exata que '{target.name}'."}

    rot_quat = direction.to_track_quat("-Z", "Y")
    cam.rotation_euler = rot_quat.to_euler(cam.rotation_mode if cam.rotation_mode in ("XYZ", "XZY", "YXZ", "YZX", "ZXY", "ZYX") else "XYZ")
    scene.camera = cam

    # Opcionalmente coloca a viewport na visão da câmera
    override = _find_override_context("VIEW_3D")
    area = override.get("area")
    if area and area.type == "VIEW_3D":
        r3d = getattr(area.spaces.active, "region_3d", None)
        if r3d:
            r3d.view_perspective = "CAMERA"

    bpy.context.view_layer.update()
    _push_undo(f"Câmera olhar para {target.name}")
    return {
        "ok": True,
        "camera": cam.name,
        "target": target.name,
        "message": f"Câmera '{cam.name}' apontada para '{target.name}'.",
        "state": _get_blender_state(),
    }


def _timeline_control(payload):
    scene = bpy.context.scene
    action = (payload.get("action") or "set_frame").strip()

    if action == "set_frame":
        frame = int(payload.get("frame", 1))
        scene.frame_set(frame)
        return {
            "ok": True,
            "frame": scene.frame_current,
            "message": f"Timeline movida para o frame {scene.frame_current}.",
            "state": _get_blender_state(),
        }

    if action == "step":
        delta = int(payload.get("delta", 1))
        alvo = scene.frame_current + delta
        alvo = max(scene.frame_start, min(scene.frame_end, alvo))
        scene.frame_set(alvo)
        return {
            "ok": True,
            "frame": scene.frame_current,
            "message": f"Timeline movida para o frame {scene.frame_current} (faixa {scene.frame_start}..{scene.frame_end}).",
            "state": _get_blender_state(),
        }

    if action in ("play", "pause", "toggle_play"):
        override = _find_override_context("VIEW_3D")
        screen = override.get("screen") or bpy.context.screen
        playing = bool(getattr(screen, "is_animation_playing", False)) if screen else False
        should_toggle = (
            action == "toggle_play"
            or (action == "play" and not playing)
            or (action == "pause" and playing)
        )
        if should_toggle:
            if override:
                with bpy.context.temp_override(**override):
                    bpy.ops.screen.animation_play()
            else:
                bpy.ops.screen.animation_play()
        now_playing = bool(getattr(screen, "is_animation_playing", False)) if screen else False
        return {
            "ok": True,
            "is_playing": now_playing,
            "frame": scene.frame_current,
            "message": "Animação reproduzindo." if now_playing else f"Animação pausada no frame {scene.frame_current}.",
            "state": _get_blender_state(),
        }

    if action == "set_range":
        f_start = int(payload.get("start", 1))
        f_end = int(payload.get("end", 250))
        if f_end < f_start:
            f_end = f_start
        scene.frame_start = f_start
        scene.frame_end = f_end
        if payload.get("jump_start"):
            scene.frame_set(f_start)
        _push_undo(f"Faixa da timeline {f_start}..{f_end}")
        return {
            "ok": True,
            "frame_start": scene.frame_start,
            "frame_end": scene.frame_end,
            "frame": scene.frame_current,
            "message": f"Faixa da timeline ajustada para {scene.frame_start}..{scene.frame_end}.",
            "state": _get_blender_state(),
        }

    return {"ok": False, "error": f"Ação de timeline desconhecida: {action}"}


def _save_project(payload):
    filepath = (payload.get("filepath") or "").strip()
    if filepath:
        folder = os.path.dirname(filepath)
        if folder and not os.path.isdir(folder):
            os.makedirs(folder, exist_ok=True)
        bpy.ops.wm.save_as_mainfile("EXEC_DEFAULT", filepath=filepath)
    elif bpy.data.is_saved and bpy.data.filepath:
        bpy.ops.wm.save_mainfile("EXEC_DEFAULT")
    else:
        return {
            "ok": False,
            "needs_filepath": True,
            "error": "Este projeto ainda não foi salvo nenhuma vez. Digite um nome/caminho (ex: D:\\MuseControl\\meu_projeto.blend) e clique em Salvar.",
        }

    saved_at = time.strftime("%H:%M:%S")
    _save_tracker["clean"] = True
    _save_tracker["saved_at"] = saved_at
    _save_tracker["filepath"] = bpy.data.filepath
    return {
        "ok": True,
        "filepath": bpy.data.filepath,
        "filename": os.path.basename(bpy.data.filepath),
        "saved_at": saved_at,
        "message": f"Projeto salvo com sucesso em {bpy.data.filepath} às {saved_at}.",
        "state": _get_blender_state(),
    }


# ---------------------------------------------------------------------------
# Seletor de Animações (Actions / Slotted Actions 5.1) e Keyframes
# ---------------------------------------------------------------------------

def _iter_action_fcurves(action, slot=None):
    """Itera F-Curves compatível com Blender 5.1 (Slotted Layered Actions) e legado."""
    if action is None:
        return []
    # API Blender 4.4 / 5.x (layers -> strips -> channelbags)
    if hasattr(action, "layers"):
        out = []
        slot_handle = getattr(slot, "handle", None) if slot is not None else None
        for layer in action.layers:
            for strip in getattr(layer, "strips", []):
                for cb in getattr(strip, "channelbags", []):
                    if slot_handle is not None and cb.slot_handle != slot_handle:
                        continue
                    out.extend(list(cb.fcurves))
        # Se filtrou por slot e não achou nada, faz fallback para todas as channelbags
        if not out and slot_handle is not None:
            for layer in action.layers:
                for strip in getattr(layer, "strips", []):
                    for cb in getattr(strip, "channelbags", []):
                        out.extend(list(cb.fcurves))
        return out
    # Fallback legado (Blender <= 4.3)
    if hasattr(action, "fcurves"):
        return list(action.fcurves)
    return []


def _action_keyframe_frames(action, slot=None):
    """Retorna lista ordenada de frames únicos com keyframe em uma Action."""
    frames = set()
    for fc in _iter_action_fcurves(action, slot=slot):
        for kp in fc.keyframe_points:
            frames.add(int(round(kp.co.x)))
    return sorted(frames)


def _resolve_anim_target(target_name=""):
    """Resolve o objeto alvo para ações/keyframes (inteligente com Armature pai)."""
    if target_name:
        obj = bpy.data.objects.get(target_name)
        if obj is not None:
            return obj

    vl = bpy.context.view_layer
    active = vl.objects.active if vl else None
    if active is not None:
        return active

    # Se nada selecionado, tenta achar uma Armature na cena
    for o in bpy.data.objects:
        if o.type == "ARMATURE":
            return o
    return bpy.data.objects[0] if len(bpy.data.objects) else None


def _suggest_rig_for(obj):
    """Se o objeto for malha ligada a uma Armature (pai ou modificador), retorna a Armature."""
    if obj is None or obj.type == "ARMATURE":
        return None
    if obj.parent and obj.parent.type == "ARMATURE":
        return obj.parent.name
    for mod in getattr(obj, "modifiers", []):
        if mod.type == "ARMATURE" and getattr(mod, "object", None):
            return mod.object.name
    return None


def _bind_compatible_slot(anim_data, action):
    """Garante que action_slot fique vinculado corretamente no Blender 5.1."""
    if not hasattr(anim_data, "action_slot") or not hasattr(action, "slots"):
        return None
    if anim_data.action_slot is not None:
        return anim_data.action_slot
    # Prioriza slot compatível com OBJECT
    for s in action.slots:
        if getattr(s, "target_id_type", "") == "OBJECT":
            try:
                anim_data.action_slot = s
                return s
            except Exception:
                pass
    # Fallback: tenta qualquer slot
    for s in action.slots:
        try:
            anim_data.action_slot = s
            return s
        except Exception:
            pass
    return None


def _get_animation_summary(active_obj):
    target = active_obj
    suggested_rig = _suggest_rig_for(active_obj)
    # Se o objeto selecionado não tem animação mas é filho de uma Armature que tem, mostra info clara
    effective_target = target
    if target is not None and (not target.animation_data or not target.animation_data.action) and suggested_rig:
        rig_obj = bpy.data.objects.get(suggested_rig)
        if rig_obj is not None:
            effective_target = rig_obj

    cur_action = None
    cur_slot = None
    if effective_target is not None and effective_target.animation_data:
        cur_action = effective_target.animation_data.action
        cur_slot = getattr(effective_target.animation_data, "action_slot", None)

    cur_action_name = cur_action.name if cur_action else None
    active_kf_frames = _action_keyframe_frames(cur_action, slot=cur_slot) if cur_action else []

    actions_list = []
    for act in sorted(bpy.data.actions, key=lambda a: a.name.lower()):
        try:
            f_start, f_end = int(round(act.frame_range[0])), int(round(act.frame_range[1]))
        except Exception:
            f_start, f_end = 1, 1
        actions_list.append({
            "name": act.name,
            "frame_start": f_start,
            "frame_end": f_end,
            "duration": max(1, f_end - f_start + 1),
            "is_active": bool(cur_action_name and act.name == cur_action_name),
            "users": int(act.users),
            "slots": [s.identifier for s in getattr(act, "slots", [])],
        })

    return {
        "target_object": effective_target.name if effective_target else None,
        "target_type_pt": TYPE_LABELS_PT.get(effective_target.type, effective_target.type) if effective_target else None,
        "suggested_rig": suggested_rig,
        "active_action": cur_action_name,
        "active_slot": getattr(cur_slot, "identifier", None) if cur_slot else None,
        "action_count": len(actions_list),
        "actions": actions_list,
        "active_keyframe_frames": active_kf_frames[:250],
        "active_keyframe_count": len(active_kf_frames),
    }


def _find_action_smart(action_name):
    """Encontra uma Action por nome exato ou normalizando múltiplos espaços e maiúsculas/minúsculas."""
    if not action_name:
        return None
    act = bpy.data.actions.get(action_name)
    if act is not None:
        return act
    norm = " ".join(action_name.split()).lower()
    for a in bpy.data.actions:
        if " ".join(a.name.split()).lower() == norm:
            return a
    return None


def _set_action(payload):
    action_name = (payload.get("action") or "").strip()
    target_name = (payload.get("target") or "").strip()
    fit_timeline = bool(payload.get("fit_timeline", True))
    jump_start = bool(payload.get("jump_start", True))

    act = _find_action_smart(action_name)
    if act is None:
        return {"ok": False, "error": f"Animação '{action_name}' não encontrada no projeto."}

    obj = _resolve_anim_target(target_name)
    if obj is None:
        return {"ok": False, "error": "Nenhum objeto encontrado na cena para aplicar a animação."}

    # Se usuário clicou na malha filha de uma Armature e não especificou alvo explícito, usa a Armature
    if not target_name:
        rig_name = _suggest_rig_for(obj)
        if rig_name:
            rig_obj = bpy.data.objects.get(rig_name)
            if rig_obj is not None:
                obj = rig_obj

    anim_data = obj.animation_data_create()
    anim_data.action = act
    slot = _bind_compatible_slot(anim_data, act)

    scene = bpy.context.scene
    f_start, f_end = int(round(act.frame_range[0])), int(round(act.frame_range[1]))
    if f_end < f_start:
        f_end = f_start

    if fit_timeline and (f_end > f_start or len(_action_keyframe_frames(act, slot=slot)) > 0):
        scene.frame_start = f_start
        scene.frame_end = max(f_start + 1, f_end)

    if jump_start:
        scene.frame_set(f_start)
    else:
        scene.frame_set(scene.frame_current)

    bpy.context.view_layer.update()
    _push_undo(f"Trocar animação para {act.name}")

    slot_txt = f" (slot {slot.identifier})" if slot else ""
    return {
        "ok": True,
        "action": act.name,
        "target": obj.name,
        "frame_start": scene.frame_start,
        "frame_end": scene.frame_end,
        "frame_current": scene.frame_current,
        "message": f"Animação '{act.name}' ativada em '{obj.name}'{slot_txt} (frames {f_start} a {f_end}).",
        "state": _get_blender_state(),
    }


def _new_action(payload):
    name = (payload.get("name") or "NovaAnimacao").strip()
    target_name = (payload.get("target") or "").strip()
    obj = _resolve_anim_target(target_name)
    if obj is None:
        return {"ok": False, "error": "Nenhum objeto selecionado para criar uma nova animação."}

    act = bpy.data.actions.new(name=name)
    anim_data = obj.animation_data_create()
    anim_data.action = act
    _bind_compatible_slot(anim_data, act)
    _push_undo(f"Criar animação {act.name}")
    return {
        "ok": True,
        "action": act.name,
        "target": obj.name,
        "message": f"Nova animação '{act.name}' criada e vinculada a '{obj.name}'.",
        "state": _get_blender_state(),
    }


def _clear_action(payload):
    target_name = (payload.get("target") or "").strip()
    obj = _resolve_anim_target(target_name)
    if obj is None or not obj.animation_data or not obj.animation_data.action:
        return {"ok": False, "error": "O objeto selecionado não possui nenhuma animação ativa para desvincular."}

    old_name = obj.animation_data.action.name
    obj.animation_data.action = None
    bpy.context.view_layer.update()
    _push_undo(f"Desvincular animação {old_name}")
    return {
        "ok": True,
        "message": f"Animação '{old_name}' desvinculada de '{obj.name}' (ela continua salva na lista de animações).",
        "state": _get_blender_state(),
    }


def _delete_action(payload):
    if payload.get("confirm") is not True:
        return {
            "ok": False,
            "error": "Exclusão bloqueada por segurança: é obrigatório confirmar antes de excluir uma animação.",
        }
    action_name = (payload.get("action") or "").strip()
    act = _find_action_smart(action_name)
    if act is None:
        return {"ok": False, "error": f"Animação '{action_name}' não foi encontrada no projeto."}

    # Desvincula de qualquer objeto que esteja usando esta Action
    for o in bpy.data.objects:
        if o.animation_data and o.animation_data.action == act:
            o.animation_data.action = None
    act.use_fake_user = False
    bpy.data.actions.remove(act, do_unlink=True)
    bpy.context.view_layer.update()
    _push_undo(f"Excluir animação {action_name}")
    return {
        "ok": True,
        "deleted": action_name,
        "message": f"Animação '{action_name}' excluída do projeto com confirmação.",
        "state": _get_blender_state(),
    }


def _purge_orphan_actions(payload):
    if payload.get("confirm") is not True:
        return {
            "ok": False,
            "error": "Limpeza bloqueada por segurança: é obrigatório confirmar antes de excluir animações órfãs.",
        }
    used_actions = set()
    for o in bpy.data.objects:
        ad = o.animation_data
        if not ad:
            continue
        if ad.action:
            used_actions.add(ad.action.name)
        for tr in getattr(ad, "nla_tracks", []):
            for st in getattr(tr, "strips", []):
                if getattr(st, "action", None):
                    used_actions.add(st.action.name)

    removed = []
    for act in list(bpy.data.actions):
        if act.name not in used_actions:
            removed.append(act.name)
            act.use_fake_user = False
            bpy.data.actions.remove(act, do_unlink=True)

    bpy.context.view_layer.update()
    if removed:
        _push_undo(f"Limpar {len(removed)} animações órfãs")
        msg = f"Limpeza concluída: {len(removed)} animações órfãs removidas do projeto."
    else:
        msg = "Nenhuma animação órfã encontrada para remover."
    return {
        "ok": True,
        "removed_count": len(removed),
        "removed": removed[:50],
        "message": msg,
        "state": _get_blender_state(),
    }


def _insert_keyframe(payload):
    target_name = (payload.get("target") or "").strip()
    channels = (payload.get("channels") or "LOCROTSCALE").upper().strip()
    scene = bpy.context.scene
    frame = int(payload.get("frame", scene.frame_current))

    obj = _resolve_anim_target(target_name)
    if obj is None:
        return {"ok": False, "error": "Nenhum objeto selecionado. Selecione um objeto antes de gravar um keyframe."}

    # IMPORTANTE: NÃO chamar scene.frame_set(frame) ANTES de keyframe_insert!
    # Se já existe um keyframe em outro frame, frame_set reavalia as curvas e apaga
    # a posição/rotação/escala recém-aplicada no objeto antes de gravar.
    saved_loc = tuple(float(v) for v in obj.location)
    saved_rot = tuple(float(v) for v in obj.rotation_euler)
    saved_scl = tuple(float(v) for v in obj.scale)
    inserted = []

    try:
        if channels == "POSE":
            if obj.type != "ARMATURE" or not obj.pose or not obj.pose.bones:
                return {"ok": False, "error": f"O objeto '{obj.name}' não é uma Armação (Armature) com ossos para gravar pose."}
            bones = [b for b in obj.pose.bones if getattr(b, "select", False)] or list(obj.pose.bones)
            for pb in bones:
                pb.keyframe_insert(data_path="location", frame=frame)
                if pb.rotation_mode == "QUATERNION":
                    pb.keyframe_insert(data_path="rotation_quaternion", frame=frame)
                elif pb.rotation_mode == "AXIS_ANGLE":
                    pb.keyframe_insert(data_path="rotation_axis_angle", frame=frame)
                else:
                    pb.keyframe_insert(data_path="rotation_euler", frame=frame)
                pb.keyframe_insert(data_path="scale", frame=frame)
            inserted.append(f"Pose ({len(bones)} ossos)")
        else:
            if channels in ("LOC", "LOCATION", "LOCROT", "LOCROTSCALE"):
                obj.keyframe_insert(data_path="location", frame=frame)
                inserted.append("Posição")
            if channels in ("ROT", "ROTATION", "LOCROT", "LOCROTSCALE"):
                if obj.rotation_mode == "QUATERNION":
                    obj.keyframe_insert(data_path="rotation_quaternion", frame=frame)
                elif obj.rotation_mode == "AXIS_ANGLE":
                    obj.keyframe_insert(data_path="rotation_axis_angle", frame=frame)
                else:
                    obj.keyframe_insert(data_path="rotation_euler", frame=frame)
                inserted.append("Rotação")
            if channels in ("SCALE", "SCL", "LOCROTSCALE"):
                obj.keyframe_insert(data_path="scale", frame=frame)
                inserted.append("Escala")

        if not inserted:
            return {"ok": False, "error": f"Canal de keyframe desconhecido: '{channels}'."}

        # Atualiza as F-Curves gravadas e só DEPOIS sincroniza a timeline para o frame
        if obj.animation_data and obj.animation_data.action:
            slot = getattr(obj.animation_data, "action_slot", None)
            for fc in _iter_action_fcurves(obj.animation_data.action, slot=slot):
                try:
                    fc.update()
                except Exception:
                    pass
        if scene.frame_current != frame:
            scene.frame_set(frame)
        bpy.context.view_layer.update()
        _push_undo(f"Inserir keyframe {obj.name} f{frame}")
        loc_r = [round(v, 2) for v in saved_loc]
        return {
            "ok": True,
            "target": obj.name,
            "frame": frame,
            "channels": inserted,
            "recorded_location": loc_r,
            "recorded_rotation_deg": [round(math.degrees(v), 1) for v in saved_rot],
            "recorded_scale": [round(v, 2) for v in saved_scl],
            "message": f"Keyframe gravado em '{obj.name}' no frame {frame} ({', '.join(inserted)} | Pos: {loc_r[0]}, {loc_r[1]}, {loc_r[2]}).",
            "state": _get_blender_state(),
        }
    except Exception as e:
        return {
            "ok": False,
            "error": f"Não foi possível gravar o keyframe em '{obj.name}': {e}",
            "traceback": traceback.format_exc(),
        }


def _delete_keyframe(payload):
    if payload.get("confirm") is not True:
        return {
            "ok": False,
            "error": "Exclusão bloqueada por segurança: confirme antes de apagar keyframes.",
        }

    target_name = (payload.get("target") or "").strip()
    scene = bpy.context.scene
    frame = int(payload.get("frame", scene.frame_current))

    obj = _resolve_anim_target(target_name)
    if obj is None:
        return {"ok": False, "error": "Nenhum objeto selecionado para apagar keyframe."}

    if not obj.animation_data or not obj.animation_data.action:
        return {"ok": False, "error": f"O objeto '{obj.name}' não tem nenhuma animação/keyframe ativo."}

    act = obj.animation_data.action
    slot = getattr(obj.animation_data, "action_slot", None)
    removed_points = 0
    for fc in _iter_action_fcurves(act, slot=slot):
        pts = fc.keyframe_points
        # Remove de trás para frente para não invalidar índices
        for i in range(len(pts) - 1, -1, -1):
            if int(round(pts[i].co.x)) == frame:
                pts.remove(pts[i], fast=True)
                removed_points += 1
        if removed_points:
            try:
                fc.update()
            except Exception:
                pass

    if removed_points == 0:
        return {
            "ok": False,
            "error": f"Não havia nenhum keyframe em '{obj.name}' no frame {frame}.",
        }

    bpy.context.view_layer.update()
    _push_undo(f"Apagar keyframe {obj.name} f{frame}")
    return {
        "ok": True,
        "target": obj.name,
        "frame": frame,
        "removed_points": removed_points,
        "message": f"Keyframes do frame {frame} apagados em '{obj.name}' ({removed_points} pontos removidos).",
        "state": _get_blender_state(),
    }


def _jump_keyframe(payload):
    direction = (payload.get("direction") or "next").lower().strip()
    target_name = (payload.get("target") or "").strip()
    scene = bpy.context.scene
    cur = scene.frame_current

    obj = _resolve_anim_target(target_name)
    if obj is None or not obj.animation_data or not obj.animation_data.action:
        # Tenta rig sugerido se o objeto for malha
        rig_name = _suggest_rig_for(obj) if obj else None
        if rig_name:
            obj = bpy.data.objects.get(rig_name)
    if obj is None or not obj.animation_data or not obj.animation_data.action:
        return {"ok": False, "error": "Nenhuma animação ativa encontrada para navegar entre keyframes."}

    act = obj.animation_data.action
    slot = getattr(obj.animation_data, "action_slot", None)
    frames = _action_keyframe_frames(act, slot=slot)
    if not frames:
        return {"ok": False, "error": f"A animação '{act.name}' ainda não tem keyframes gravados."}

    if direction == "prev":
        earlier = [f for f in frames if f < cur]
        dest = earlier[-1] if earlier else frames[0]
    else:
        later = [f for f in frames if f > cur]
        dest = later[0] if later else frames[-1]

    scene.frame_set(dest)
    return {
        "ok": True,
        "frame": dest,
        "message": f"Timeline pulou para o keyframe no frame {dest} ({act.name}).",
        "state": _get_blender_state(),
    }


# ---------------------------------------------------------------------------
# Introspecção viva de qualquer menu do Blender (*_MT_*)
# ---------------------------------------------------------------------------

class _PropBag:
    def __init__(self):
        object.__setattr__(self, "_props", {})

    def __setattr__(self, k, v):
        if isinstance(v, (str, int, float, bool, list, tuple)) or v is None:
            self._props[k] = v
        else:
            self._props[k] = str(v)

    def __getattr__(self, k):
        return None


class _FakeLayout:
    def __init__(self, items=None, op_ctx="INVOKE_DEFAULT", enabled=True):
        self.items = items if items is not None else []
        self.operator_context = op_ctx
        self.enabled = enabled
        self.active = True
        self.use_property_split = False
        self.use_property_decorate = False
        self.scale_x = 1.0
        self.scale_y = 1.0
        self.alignment = "EXPAND"

    def _sub(self):
        return _FakeLayout(self.items, self.operator_context, self.enabled)

    def row(self, **kw): return self._sub()
    def column(self, **kw): return self._sub()
    def column_flow(self, **kw): return self._sub()
    def grid_flow(self, **kw): return self._sub()
    def box(self, **kw): return self._sub()
    def split(self, **kw): return self._sub()
    def separator(self, **kw):
        if self.items and self.items[-1].get("type") != "separator":
            self.items.append({"type": "separator"})
    def separator_spacer(self): pass

    def label(self, text="", **kw):
        if text:
            self.items.append({"type": "label", "text": str(text)})

    def operator(self, op_id, text="", icon="NONE", **kw):
        bag = _PropBag()
        lbl = text
        description = ""
        has_filepath = False
        try:
            mod, fn = op_id.split(".", 1)
            op_obj = getattr(getattr(bpy.ops, mod), fn)
            rna = op_obj.get_rna_type()
            if not lbl:
                lbl = rna.name
            description = getattr(rna, "description", "") or ""
            has_filepath = "filepath" in rna.properties
        except Exception:
            if not lbl:
                lbl = op_id

        item = {
            "type": "operator",
            "id": op_id,
            "text": str(lbl),
            "description": str(description),
            "ctx": self.operator_context,
            "enabled": bool(self.enabled),
            "has_filepath": has_filepath,
            "props": bag._props,
        }
        self.items.append(item)
        return bag

    def menu(self, menu_id, text="", icon="NONE", **kw):
        cls = getattr(bpy.types, menu_id, None)
        if menu_id == "TOPBAR_MT_file_open_recent":
            lbl = text or "Open Recent"
        elif menu_id == "TOPBAR_MT_undo_history":
            lbl = text or "Undo History"
        else:
            lbl = text or (getattr(cls, "bl_label", "") if cls else "") or menu_id
        self.items.append({
            "type": "menu",
            "id": menu_id,
            "text": str(lbl),
        })

    def operator_menu_enum(self, op_id, prop, text="", **kw):
        self.items.append({
            "type": "operator_menu_enum",
            "id": op_id,
            "prop": prop,
            "text": str(text or op_id),
        })

    def prop(self, data, prop, text="", **kw):
        val = None
        target = None
        try:
            val = getattr(data, prop)
            if data == bpy.context.tool_settings:
                target = "tool_settings"
            elif data == bpy.context.scene.render:
                target = "scene.render"
            elif data == bpy.context.screen:
                target = "screen"
            elif data == bpy.context.scene:
                target = "scene"
            elif data == bpy.context.preferences.edit:
                target = "preferences.edit"
        except Exception:
            pass
        if isinstance(val, bool) and target:
            self.items.append({
                "type": "prop_toggle",
                "target": target,
                "prop": prop,
                "text": str(text or prop.replace("_", " ").title()),
                "value": val,
            })
        else:
            self.items.append({
                "type": "prop",
                "prop": prop,
                "text": str(text or prop),
                "value": str(val) if val is not None else "",
            })

    def prop_menu_enum(self, data, prop, text="", **kw):
        self.items.append({"type": "label", "text": str(text or prop)})

    def menu_contents(self, menu_id):
        sub = _introspect_menu(menu_id, depth=1)
        self.items.extend(sub.get("items", []))


def _introspect_menu(menu_id, depth=2, _seen=None):
    if _seen is None:
        _seen = set()

    if menu_id == "TOPBAR_MT_file_open_recent":
        recents = _get_recent_files()
        items = []
        for fp in recents:
            items.append({
                "type": "operator",
                "id": "wm.open_mainfile",
                "text": os.path.basename(fp) + f"  ({os.path.dirname(fp)})",
                "description": f"Abrir arquivo recente: {fp}",
                "ctx": "EXEC_DEFAULT",
                "enabled": os.path.exists(fp),
                "has_filepath": True,
                "props": {"filepath": fp},
            })
        if not items:
            items.append({"type": "label", "text": "(Nenhum arquivo recente encontrado)"})
        return {"id": menu_id, "label": "Open Recent", "items": items}

    cls = getattr(bpy.types, menu_id, None)
    if cls is None:
        return {"id": menu_id, "label": menu_id, "items": [], "error": f"Menu não encontrado: {menu_id}"}

    fl = _FakeLayout()

    class _FakeSelf:
        layout = fl

    override = _find_override_context("VIEW_3D")
    try:
        if override:
            with bpy.context.temp_override(**override):
                cls.draw(_FakeSelf(), bpy.context)
        else:
            cls.draw(_FakeSelf(), bpy.context)
    except Exception as e:
        fl.items.append({"type": "label", "text": f"[Aviso ao ler menu: {e}]"})

    if depth > 0 and menu_id not in _seen:
        next_seen = set(_seen) | {menu_id}
        for it in fl.items:
            if it.get("type") == "menu":
                sub_id = it["id"]
                if sub_id not in next_seen:
                    sub_data = _introspect_menu(sub_id, depth=depth - 1, _seen=next_seen)
                    it["children"] = sub_data.get("items", [])

    return {
        "id": menu_id,
        "label": getattr(cls, "bl_label", "") or menu_id,
        "items": fl.items,
    }


def _list_menus(query=""):
    q = (query or "").strip().lower()
    result = []
    for name in dir(bpy.types):
        if "_MT_" not in name:
            continue
        if q and q not in name.lower():
            continue
        cls = getattr(bpy.types, name, None)
        label = getattr(cls, "bl_label", "") if cls else ""
        result.append({"id": name, "label": str(label or name)})
    result.sort(key=lambda x: x["id"])
    return result


# ---------------------------------------------------------------------------
# Execução de operadores, toggles e Python na thread principal
# ---------------------------------------------------------------------------

def _execute_operator(payload):
    op_id = payload.get("op", "").strip()
    if "." not in op_id:
        return {"ok": False, "error": f"Operador inválido: '{op_id}' (use formato modulo.operador)"}

    mod_name, fn_name = op_id.split(".", 1)
    mod = getattr(bpy.ops, mod_name, None)
    if mod is None:
        return {"ok": False, "error": f"Módulo bpy.ops.{mod_name} não encontrado no Blender."}
    op_func = getattr(mod, fn_name, None)
    if op_func is None:
        return {"ok": False, "error": f"Operador bpy.ops.{op_id} não encontrado no Blender."}

    props = dict(payload.get("props") or {})
    props = {k: v for k, v in props.items() if v is not None}

    req_ctx = payload.get("ctx") or "INVOKE_DEFAULT"
    exec_ctx = "EXEC_DEFAULT" if req_ctx.startswith("EXEC") else "INVOKE_DEFAULT"

    if "filepath" in props and props["filepath"] and payload.get("force_invoke") is not True:
        exec_ctx = "EXEC_DEFAULT"

    if op_id == "wm.save_mainfile" and bpy.data.is_saved and payload.get("force_invoke") is not True:
        exec_ctx = "EXEC_DEFAULT"

    # File > New / Revert / Factory Settings já passam por confirmação no painel HTML:
    # executar com EXEC_DEFAULT evita ficar preso em ['INTERFACE'] dentro do Blender.
    if op_id in ("wm.read_homefile", "wm.revert_mainfile", "wm.read_factory_settings") and payload.get("force_invoke") is not True:
        exec_ctx = "EXEC_DEFAULT"

    if op_id == "wm.quit_blender":
        def _do_quit():
            try:
                bpy.ops.wm.quit_blender("EXEC_DEFAULT")
            except Exception:
                pass
            return None
        bpy.app.timers.register(_do_quit, first_interval=0.15)
        return {
            "ok": True,
            "op": op_id,
            "result": ["QUITTING"],
            "message": "Blender está encerrando...",
        }

    area_type = payload.get("area_type") or "VIEW_3D"
    override = _find_override_context(area_type)

    try:
        if override:
            with bpy.context.temp_override(**override):
                res = op_func(exec_ctx, **props)
        else:
            res = op_func(exec_ctx, **props)

        res_list = sorted(list(res)) if isinstance(res, set) else [str(res)]
        if "RUNNING_MODAL" in res_list:
            msg = f"Janela/diálogo aberto no Blender para {op_id}."
        elif "FINISHED" in res_list:
            msg = f"Comando {op_id} executado com sucesso."
        elif "CANCELLED" in res_list:
            msg = f"O comando {op_id} foi cancelado pelo Blender (verifique se o projeto já está salvo ou se há um objeto selecionado)."
        else:
            msg = f"Comando {op_id} retornou: {res_list}"

        return {
            "ok": "CANCELLED" not in res_list,
            "op": op_id,
            "ctx": exec_ctx,
            "props": props,
            "result": res_list,
            "message": msg,
            "state": _get_blender_state(),
        }
    except Exception as e:
        return {
            "ok": False,
            "op": op_id,
            "ctx": exec_ctx,
            "props": props,
            "error": str(e),
            "traceback": traceback.format_exc(),
        }


def _execute_prop_toggle(payload):
    target = payload.get("target")
    prop = payload.get("prop")
    obj = None
    if target == "tool_settings":
        obj = bpy.context.tool_settings
    elif target == "scene.render":
        obj = bpy.context.scene.render
    elif target == "screen":
        obj = bpy.context.screen
    elif target == "scene":
        obj = bpy.context.scene
    elif target == "preferences.edit":
        obj = bpy.context.preferences.edit

    if obj is None or not hasattr(obj, prop):
        return {"ok": False, "error": f"Propriedade não encontrada: {target}.{prop}"}

    cur = bool(getattr(obj, prop))
    new_val = not cur
    setattr(obj, prop, new_val)
    return {
        "ok": True,
        "target": target,
        "prop": prop,
        "value": new_val,
        "message": f"Opção {prop} alterada para {'ligada' if new_val else 'desligada'}.",
    }


def _execute_python(payload):
    code = payload.get("code", "")
    if not code.strip():
        return {"ok": False, "error": "O campo de código Python está vazio."}
    buf = io.StringIO()
    local_ns = {"bpy": bpy, "result": None}
    override = _find_override_context("VIEW_3D")
    try:
        with contextlib.redirect_stdout(buf):
            if override:
                with bpy.context.temp_override(**override):
                    exec(code, {"bpy": bpy, "__builtins__": __builtins__}, local_ns)
            else:
                exec(code, {"bpy": bpy, "__builtins__": __builtins__}, local_ns)
        out_txt = buf.getvalue().strip()
        if "_tt_orig_rot" not in code and "region_3d" not in code:
            _push_undo("MuseControl Python")
        return {
            "ok": True,
            "stdout": buf.getvalue(),
            "result": repr(local_ns.get("result")) if local_ns.get("result") is not None else None,
            "message": out_txt or "Código Python executado com sucesso no Blender Live.",
            "state": _get_blender_state(),
        }
    except Exception as e:
        return {
            "ok": False,
            "stdout": buf.getvalue(),
            "error": str(e),
            "traceback": traceback.format_exc(),
        }


# ---------------------------------------------------------------------------
# Ferramentas Rápidas PT-BR (Busca por Área) & Receitas Prontas (v4)
# ---------------------------------------------------------------------------

def _apply_quick_tool(payload):
    tool_id = (payload.get("tool") or "").strip()
    params = dict(payload.get("params") or {})
    vl = bpy.context.view_layer
    obj = vl.objects.active if vl else None
    override = _find_override_context("VIEW_3D")

    def _need_mesh():
        if obj is None or obj.type != "MESH":
            return "Selecione um objeto do tipo Malha (ex: Cube) na Lista de Objetos antes de aplicar esta ferramenta."
        return None

    try:
        if tool_id == "bevel":
            err = _need_mesh()
            if err: return {"ok": False, "error": err}
            mod = obj.modifiers.new(name="Bevel", type="BEVEL")
            mod.width = float(params.get("width", 0.08))
            mod.segments = int(params.get("segments", 3))
            msg = f"Bordas arredondadas (Bevel width={mod.width}, segments={mod.segments}) aplicado em '{obj.name}'."
        elif tool_id == "subsurf":
            err = _need_mesh()
            if err: return {"ok": False, "error": err}
            mod = obj.modifiers.new(name="Subdivision", type="SUBSURF")
            mod.levels = int(params.get("levels", 2))
            mod.render_levels = int(params.get("render_levels", 2))
            msg = f"Subdivision Surface (nível {mod.levels}) aplicado em '{obj.name}'."
        elif tool_id == "shade_smooth":
            err = _need_mesh()
            if err: return {"ok": False, "error": err}
            for poly in obj.data.polygons:
                poly.use_smooth = True
            obj.data.update()
            msg = f"Sombreamento suave (Shade Smooth) aplicado em '{obj.name}'."
        elif tool_id == "shade_flat":
            err = _need_mesh()
            if err: return {"ok": False, "error": err}
            for poly in obj.data.polygons:
                poly.use_smooth = False
            obj.data.update()
            msg = f"Sombreamento plano (Shade Flat) aplicado em '{obj.name}'."
        elif tool_id == "mirror":
            err = _need_mesh()
            if err: return {"ok": False, "error": err}
            mod = obj.modifiers.new(name="Mirror", type="MIRROR")
            mod.use_axis[0] = True
            msg = f"Modificador Espelhar (Mirror eixo X) aplicado em '{obj.name}'."
        elif tool_id == "solidify":
            err = _need_mesh()
            if err: return {"ok": False, "error": err}
            mod = obj.modifiers.new(name="Solidify", type="SOLIDIFY")
            mod.thickness = float(params.get("thickness", 0.05))
            msg = f"Espessura (Solidify {mod.thickness}m) aplicada em '{obj.name}'."
        elif tool_id == "decimate":
            err = _need_mesh()
            if err: return {"ok": False, "error": err}
            mod = obj.modifiers.new(name="Decimate", type="DECIMATE")
            mod.ratio = float(params.get("ratio", 0.5))
            msg = f"Redução de polígonos (Decimate {int(mod.ratio*100)}%) aplicada em '{obj.name}'."
        elif tool_id == "apply_scale":
            if obj is None:
                return {"ok": False, "error": "Selecione um objeto antes de aplicar a escala."}
            with bpy.context.temp_override(**override):
                bpy.ops.object.transform_apply(location=False, rotation=False, scale=True)
            msg = f"Escala aplicada (normalizada para 1,1,1) em '{obj.name}'."
        elif tool_id == "duplicate":
            if obj is None:
                return {"ok": False, "error": "Selecione um objeto para duplicar."}
            new_obj = obj.copy()
            if obj.data:
                new_obj.data = obj.data.copy()
            bpy.context.collection.objects.link(new_obj)
            new_obj.location.x += 1.5
            for o in vl.objects:
                try: o.select_set(False)
                except Exception: pass
            new_obj.select_set(True)
            vl.objects.active = new_obj
            msg = f"Objeto '{obj.name}' duplicado como '{new_obj.name}' (deslocado +1.5m em X)."
        elif tool_id in ("add_cube", "add_sphere", "add_plane", "add_cylinder", "add_cone", "add_torus", "add_monkey"):
            op_map = {
                "add_cube": ("Cubo", bpy.ops.mesh.primitive_cube_add),
                "add_sphere": ("Esfera", bpy.ops.mesh.primitive_uv_sphere_add),
                "add_plane": ("Plano (Chão)", bpy.ops.mesh.primitive_plane_add),
                "add_cylinder": ("Cilindro", bpy.ops.mesh.primitive_cylinder_add),
                "add_cone": ("Cone", bpy.ops.mesh.primitive_cone_add),
                "add_torus": ("Rosquinha (Torus)", bpy.ops.mesh.primitive_torus_add),
                "add_monkey": ("Suzanne (Macaco)", bpy.ops.mesh.primitive_monkey_add),
            }
            lbl, fn = op_map[tool_id]
            loc = tuple(float(x) for x in params.get("location", [0, 0, 0]))
            with bpy.context.temp_override(**override):
                fn(location=loc)
            created = vl.objects.active
            if tool_id == "add_plane" and created:
                created.scale = (5.0, 5.0, 1.0)
            msg = f"{lbl} adicionado na cena como '{created.name if created else lbl}'."
        elif tool_id in ("add_light_sun", "add_light_point", "add_light_area"):
            ltype = {"add_light_sun": "SUN", "add_light_point": "POINT", "add_light_area": "AREA"}[tool_id]
            with bpy.context.temp_override(**override):
                bpy.ops.object.light_add(type=ltype, location=(3.0, -3.0, 5.0))
            created = vl.objects.active
            if created and created.data:
                created.data.energy = 3.0 if ltype == "SUN" else 200.0
            msg = f"Luz ({ltype}) adicionada como '{created.name if created else ltype}'."
        elif tool_id == "add_camera":
            with bpy.context.temp_override(**override):
                bpy.ops.object.camera_add(location=(5.0, -5.0, 3.5), rotation=(math.radians(65), 0, math.radians(45)))
            created = vl.objects.active
            if created:
                bpy.context.scene.camera = created
            msg = f"Nova câmera '{created.name if created else 'Camera'}' adicionada e definida como ativa."
        elif tool_id == "set_color":
            err = _need_mesh()
            if err: return {"ok": False, "error": err}
            hex_c = (params.get("hex") or "#2ecc71").lstrip("#")
            if len(hex_c) == 6:
                rgb = tuple(int(hex_c[i:i+2], 16) / 255.0 for i in (0, 2, 4))
            else:
                rgb = (0.2, 0.8, 0.4)
            rough = float(params.get("roughness", 0.45))
            metal = float(params.get("metallic", 0.0))
            mat_name = f"Mat_{obj.name}"
            mat = obj.active_material or bpy.data.materials.new(name=mat_name)
            mat.use_nodes = True
            bsdf = mat.node_tree.nodes.get("Principled BSDF")
            if bsdf:
                bsdf.inputs["Base Color"].default_value = (rgb[0], rgb[1], rgb[2], 1.0)
                if "Roughness" in bsdf.inputs:
                    bsdf.inputs["Roughness"].default_value = rough
                if "Metallic" in bsdf.inputs:
                    bsdf.inputs["Metallic"].default_value = metal
            if not obj.data.materials:
                obj.data.materials.append(mat)
            else:
                obj.active_material = mat
            msg = f"Material de '{obj.name}' atualizado para cor #{hex_c} (rugosidade={rough}, metálico={metal})."
        elif tool_id == "set_engine":
            eng = (params.get("engine") or "BLENDER_EEVEE").strip()
            bpy.context.scene.render.engine = eng
            msg = f"Motor de render alterado para {eng}."
        else:
            return {"ok": False, "error": f"Ferramenta rápida não reconhecida: '{tool_id}'."}

        bpy.context.view_layer.update()
        _push_undo(f"Ferramenta {tool_id}")
        return {"ok": True, "tool": tool_id, "message": msg, "state": _get_blender_state()}
    except Exception as e:
        return {"ok": False, "error": f"Erro ao executar ferramenta '{tool_id}': {e}", "traceback": traceback.format_exc()}


def _run_recipe(payload):
    recipe_id = (payload.get("recipe") or "").strip()
    params = dict(payload.get("params") or {})
    steps_log = []

    if recipe_id == "walk_a_to_b":
        target = (params.get("target") or "").strip()
        obj = _resolve_anim_target(target)
        if obj is None:
            return {"ok": False, "error": "Selecione um objeto (ex: Cube, Sapo ou Robô) antes de rodar a receita."}
        f1 = int(params.get("frame_start", 1))
        f2 = int(params.get("frame_end", 60))
        pos_a = [float(v) for v in params.get("pos_a", [0, 0, 0])]
        pos_b = [float(v) for v in params.get("pos_b", [4, 0, 0])]
        anim_name = (params.get("action") or "").strip()

        if anim_name and bpy.data.actions.get(anim_name):
            r_act = _set_action({"action": anim_name, "target": obj.name, "fit_timeline": False, "jump_start": False})
            steps_log.append(r_act.get("message", f"Animação {anim_name} ativada."))

        bpy.context.scene.frame_start = min(f1, f2)
        bpy.context.scene.frame_end = max(f1, f2)
        obj.location = tuple(pos_a)
        r_k1 = _insert_keyframe({"target": obj.name, "frame": f1, "channels": "LOCATION"})
        steps_log.append(r_k1.get("message", f"Ponto A gravado no frame {f1}."))

        obj.location = tuple(pos_b)
        r_k2 = _insert_keyframe({"target": obj.name, "frame": f2, "channels": "LOCATION"})
        steps_log.append(r_k2.get("message", f"Ponto B gravado no frame {f2}."))

        bpy.context.scene.frame_set(f1)
        return {
            "ok": True,
            "recipe": recipe_id,
            "steps": steps_log,
            "message": f"Receita 'Andar de A até B' concluída em '{obj.name}': {pos_a} (f{f1}) -> {pos_b} (f{f2}).",
            "state": _get_blender_state(),
        }

    if recipe_id == "switch_anim_and_render":
        anim_name = (params.get("action") or "").strip()
        frame = int(params.get("frame", 15))
        pct = int(params.get("percentage", 50))
        if anim_name:
            r_act = _set_action({"action": anim_name, "fit_timeline": True, "jump_start": False})
            if not r_act.get("ok"):
                return r_act
            steps_log.append(r_act.get("message", ""))
        bpy.context.scene.frame_set(frame)
        steps_log.append(f"Timeline movida para o frame {frame}.")
        r_ren = _render_live({"percentage": pct})
        if not r_ren.get("ok"):
            return r_ren
        steps_log.append(r_ren.get("message", ""))
        r_ren["recipe"] = recipe_id
        r_ren["steps"] = steps_log
        r_ren["message"] = f"Receita concluída: {' | '.join(steps_log)}"
        return r_ren

    if recipe_id == "reset_timeline_250":
        return _timeline_control({"action": "set_range", "start": 1, "end": 250, "jump_start": True})

    return {"ok": False, "error": f"Receita desconhecida: '{recipe_id}'."}


# ---------------------------------------------------------------------------
# Sequenciador de Animações NLA (v5 — encadeamento com transição suave)
# ---------------------------------------------------------------------------

def _bind_strip_slot(strip, action):
    """Vincula action_slot compatível no NLA Strip (Blender 5.1 Slotted Actions)."""
    if not hasattr(strip, "action_slot") or not hasattr(action, "slots"):
        return None
    if strip.action_slot is not None:
        return strip.action_slot
    for s in action.slots:
        if getattr(s, "target_id_type", "") == "OBJECT":
            try:
                strip.action_slot = s
                return s
            except Exception:
                pass
    for s in action.slots:
        try:
            strip.action_slot = s
            return s
        except Exception:
            pass
    return None


def _resolve_nla_target(target_name="", active_obj=None):
    """Resolve o objeto alvo de NLA (prioriza alvo explícito, depois Armature se malha rigada)."""
    if target_name:
        obj = bpy.data.objects.get(target_name)
        if obj is not None:
            return obj

    obj = active_obj
    if obj is None:
        vl = bpy.context.view_layer
        obj = vl.objects.active if vl else None

    if obj is not None:
        rig_name = _suggest_rig_for(obj)
        if rig_name:
            rig = bpy.data.objects.get(rig_name)
            if rig is not None:
                return rig
        # Se o objeto selecionado não tem NLA nem é Armature, mas existe uma Armature com NLA ou actions na cena
        if obj.type != "ARMATURE" and (not obj.animation_data or not obj.animation_data.nla_tracks):
            for o in bpy.data.objects:
                if o.type == "ARMATURE":
                    return o
        return obj

    for o in bpy.data.objects:
        if o.type == "ARMATURE":
            return o
    return bpy.data.objects[0] if len(bpy.data.objects) else None


def _get_nla_summary(active_obj):
    target = _resolve_nla_target("", active_obj)
    if target is None:
        return {
            "target_object": None,
            "target_type_pt": None,
            "use_nla": False,
            "tracks": [],
            "strips": [],
            "total_strips": 0,
            "sequence_start": 1,
            "sequence_end": 1,
        }

    ad = target.animation_data
    tracks_out = []
    flat_strips = []
    min_f = None
    max_f = None

    if ad and ad.nla_tracks:
        for tr in ad.nla_tracks:
            st_list = []
            for st in tr.strips:
                fs = int(round(st.frame_start))
                fe = int(round(st.frame_end))
                if min_f is None or fs < min_f:
                    min_f = fs
                if max_f is None or fe > max_f:
                    max_f = fe
                spd = round(1.0 / st.scale, 2) if st.scale and st.scale > 0 else 1.0
                item = {
                    "track": tr.name,
                    "name": st.name,
                    "action": st.action.name if st.action else "",
                    "frame_start": fs,
                    "frame_end": fe,
                    "duration": max(1, fe - fs + 1),
                    "blend_in": round(float(st.blend_in), 1),
                    "repeat": round(float(st.repeat), 2),
                    "speed": spd,
                    "mute": bool(st.mute or tr.mute),
                }
                st_list.append(item)
                flat_strips.append(item)
            tracks_out.append({
                "name": tr.name,
                "mute": bool(tr.mute),
                "strips": st_list,
            })

    flat_strips.sort(key=lambda x: (x["frame_start"], x["frame_end"]))
    nla_active_real = bool(ad and ad.use_nla and ad.nla_tracks and any(not tr.mute for tr in ad.nla_tracks))
    has_muse_seq = bool(ad and ad.nla_tracks and any(tr.name.startswith("MuseSeq_") for tr in ad.nla_tracks))
    return {
        "target_object": target.name,
        "target_type_pt": TYPE_LABELS_PT.get(target.type, target.type),
        "use_nla": nla_active_real,
        "has_muse_sequence": has_muse_seq,
        "has_blocking_action": bool(ad and ad.action is not None),
        "tracks": tracks_out,
        "strips": flat_strips,
        "total_strips": len(flat_strips),
        "sequence_start": min_f if min_f is not None else 1,
        "sequence_end": max_f if max_f is not None else 1,
    }


def _nla_build_sequence(payload):
    """Monta uma sequência NLA completa com transições suaves (blend) entre animações."""
    items = payload.get("items") or []
    if not items:
        return {"ok": False, "error": "Adicione pelo menos 1 animação na fila antes de aplicar a sequência NLA."}

    target_name = (payload.get("target") or "").strip()
    start_frame = int(payload.get("start_frame", 1))
    fit_timeline = bool(payload.get("fit_timeline", True))
    jump_start = bool(payload.get("jump_start", True))

    obj = _resolve_nla_target(target_name)
    if obj is None:
        return {"ok": False, "error": "Nenhum objeto ou Armação encontrado na cena para montar a sequência NLA."}

    # Valida todas as animações antes de alterar a cena
    resolved_items = []
    for idx, it in enumerate(items):
        act_name = (it.get("action") or "").strip()
        act = _find_action_smart(act_name)
        if act is None:
            return {
                "ok": False,
                "error": f"Item {idx + 1} da sequência: animação '{act_name}' não foi encontrada no projeto.",
            }
        repeat = max(0.1, float(it.get("repeat", 1.0)))
        speed = max(0.1, min(10.0, float(it.get("speed", 1.0))))
        blend = max(0.0, float(it.get("blend", 8.0)))
        resolved_items.append({"action": act, "repeat": repeat, "speed": speed, "blend": blend})

    ad = obj.animation_data_create()
    # Limpa faixas NLA anteriores gerenciadas (ou todas do objeto para sequência limpa)
    for tr in list(ad.nla_tracks):
        ad.nla_tracks.remove(tr)

    # Desvincula o Action ativo para que o NLA domine a reprodução sem bloqueio
    ad.action = None
    ad.use_nla = True

    cursor = float(start_frame)
    prev_len = 0.0
    built_summary = []

    for idx, spec in enumerate(resolved_items):
        act = spec["action"]
        repeat = spec["repeat"]
        speed = spec["speed"]
        blend = spec["blend"]

        overlap = 0.0
        if idx > 0 and blend > 0:
            overlap = min(blend, max(0.0, prev_len * 0.5))

        strip_start = max(float(start_frame), cursor - overlap)
        tr = ad.nla_tracks.new()
        tr.name = f"MuseSeq_{idx + 1:02d}_{act.name[:24]}"
        st = tr.strips.new(act.name, int(round(strip_start)), act)
        _bind_strip_slot(st, act)

        st.repeat = repeat
        st.scale = 1.0 / speed
        st.blend_type = "REPLACE"
        st.extrapolation = "HOLD_FORWARD"
        st.blend_in = overlap if idx > 0 else 0.0
        st.blend_out = 0.0

        # Recalcula fim real do strip após repeat e scale
        st_start = float(st.frame_start)
        st_end = float(st.frame_end)
        prev_len = max(1.0, st_end - st_start)
        cursor = st_end

        built_summary.append({
            "index": idx + 1,
            "action": act.name,
            "frame_start": int(round(st_start)),
            "frame_end": int(round(st_end)),
            "blend_in": round(overlap, 1),
            "repeat": repeat,
            "speed": speed,
        })

    scene = bpy.context.scene
    seq_start = built_summary[0]["frame_start"]
    seq_end = max(s["frame_end"] for s in built_summary)
    if fit_timeline:
        scene.frame_start = seq_start
        scene.frame_end = max(seq_start + 1, seq_end)
    if jump_start:
        scene.frame_set(seq_start)
    else:
        scene.frame_set(scene.frame_current)

    bpy.context.view_layer.update()
    _push_undo(f"Sequência NLA ({len(built_summary)} animações)")

    resumo_txt = " → ".join(f"{s['action']} (f{s['frame_start']}..{s['frame_end']})" for s in built_summary)
    return {
        "ok": True,
        "target": obj.name,
        "strips": built_summary,
        "sequence_start": seq_start,
        "sequence_end": seq_end,
        "message": f"Sequência NLA aplicada em '{obj.name}' ({len(built_summary)} animações, frames {seq_start}..{seq_end}): {resumo_txt}.",
        "state": _get_blender_state(),
    }


def _nla_clear(payload):
    if payload.get("confirm") is not True:
        return {
            "ok": False,
            "error": "Limpeza bloqueada por segurança: é obrigatório confirmar antes de apagar as faixas NLA.",
        }
    target_name = (payload.get("target") or "").strip()
    obj = _resolve_nla_target(target_name)
    if obj is None or not obj.animation_data or not obj.animation_data.nla_tracks:
        return {"ok": False, "error": "Não há nenhuma faixa NLA neste objeto para limpar."}

    count = len(obj.animation_data.nla_tracks)
    for tr in list(obj.animation_data.nla_tracks):
        obj.animation_data.nla_tracks.remove(tr)

    if obj.type == "ARMATURE" and obj.pose:
        for pb in obj.pose.bones:
            pb.location = (0.0, 0.0, 0.0)
            pb.rotation_quaternion = (1.0, 0.0, 0.0, 0.0)
            pb.rotation_euler = (0.0, 0.0, 0.0)
            pb.scale = (1.0, 1.0, 1.0)

    scene = bpy.context.scene
    if payload.get("reset_timeline", True):
        scene.frame_start = 1
        scene.frame_end = 250
        scene.frame_set(1)

    bpy.context.view_layer.update()
    _push_undo(f"Limpar NLA de {obj.name}")
    return {
        "ok": True,
        "removed_tracks": count,
        "message": f"Sequência NLA limpa em '{obj.name}' ({count} faixas removidas, timeline restaurada para 1..250; as animações originais continuam salvas).",
        "state": _get_blender_state(),
    }


def _nla_toggle_use(payload):
    target_name = (payload.get("target") or "").strip()
    obj = _resolve_nla_target(target_name)
    if obj is None:
        return {"ok": False, "error": "Nenhum objeto encontrado para alternar o NLA."}
    ad = obj.animation_data_create()
    # Considera ativo se use_nla=True e houver ao menos uma faixa não silenciada
    has_unmuted = any(not tr.mute for tr in ad.nla_tracks) if ad.nla_tracks else bool(ad.use_nla)
    currently_active = bool(ad.use_nla) and has_unmuted
    new_val = (not currently_active) if "enabled" not in payload else bool(payload["enabled"])

    ad.use_nla = new_val
    for tr in ad.nla_tracks:
        tr.mute = not new_val
        for st in tr.strips:
            st.mute = not new_val

    paused_play = False
    if not new_val:
        override = _find_override_context("VIEW_3D")
        screen = override.get("screen") or bpy.context.screen
        if screen and getattr(screen, "is_animation_playing", False):
            try:
                if override:
                    with bpy.context.temp_override(**override):
                        bpy.ops.screen.animation_play()
                else:
                    bpy.ops.screen.animation_play()
                paused_play = True
            except Exception:
                pass
        if obj.type == "ARMATURE" and obj.pose:
            # Limpa a pose residual para que desligar o NLA tenha efeito imediato e visível
            for pb in obj.pose.bones:
                pb.location = (0.0, 0.0, 0.0)
                pb.rotation_quaternion = (1.0, 0.0, 0.0, 0.0)
                pb.rotation_euler = (0.0, 0.0, 0.0)
                pb.scale = (1.0, 1.0, 1.0)

    bpy.context.scene.frame_set(bpy.context.scene.frame_current)
    bpy.context.view_layer.update()
    _push_undo("Alternar uso de NLA")
    extra_pause = " e Play pausado" if paused_play else ""
    return {
        "ok": True,
        "use_nla": new_val,
        "paused_play": paused_play,
        "message": (
            f"Sequência NLA em '{obj.name}' LIGADA (faixas ativas)."
            if new_val
            else f"Sequência NLA em '{obj.name}' DESLIGADA (faixas silenciadas, pose resetada{extra_pause})."
        ),
        "state": _get_blender_state(),
    }


# ---------------------------------------------------------------------------
# Módulo 2: Rig & Bones (Pose Mode, Rotação Quaternion/Euler, Keyframe de Ossos)
# ---------------------------------------------------------------------------

def _classify_bone_pt(name):
    low = (name or "").lower()
    is_left = any(k in low for k in ("left", ".l", "_l", "esq"))
    is_right = any(k in low for k in ("right", ".r", "_r", "dir"))
    if any(k in low for k in ("head", "neck", "jaw", "eye", "cabeca", "pescoco")):
        return "Cabeça"
    if any(k in low for k in ("hand", "finger", "thumb", "index", "middle", "ring", "pinky", "mao", "dedo")):
        return "Mão Esq" if is_left else ("Mão Dir" if is_right else "Mãos")
    if any(k in low for k in ("shoulder", "arm", "forearm", "clavicle", "braco", "ombro")):
        return "Braço Esq" if is_left else ("Braço Dir" if is_right else "Braços")
    if any(k in low for k in ("upleg", "leg", "foot", "toe", "thigh", "shin", "calf", "perna", "pe")):
        return "Perna Esq" if is_left else ("Perna Dir" if is_right else "Pernas")
    if any(k in low for k in ("hips", "spine", "pelvis", "root", "torso", "chest", "tronco", "quadril")):
        return "Tronco"
    return "Outro"


def _get_bone_rot_deg(pb):
    if pb.rotation_mode == "QUATERNION":
        eul = pb.rotation_quaternion.to_euler("XYZ")
    elif pb.rotation_mode == "AXIS_ANGLE":
        aa = pb.rotation_axis_angle
        from mathutils import Quaternion
        q = Quaternion(Vector((aa[1], aa[2], aa[3])), aa[0])
        eul = q.to_euler("XYZ")
    else:
        eul = pb.rotation_euler
    return [
        0.0 if abs(round(math.degrees(float(eul.x)), 1)) < 1e-6 else round(math.degrees(float(eul.x)), 1),
        0.0 if abs(round(math.degrees(float(eul.y)), 1)) < 1e-6 else round(math.degrees(float(eul.y)), 1),
        0.0 if abs(round(math.degrees(float(eul.z)), 1)) < 1e-6 else round(math.degrees(float(eul.z)), 1),
    ]


def _set_bone_rot_deg(pb, deg_xyz):
    eul = Euler((math.radians(float(deg_xyz[0])), math.radians(float(deg_xyz[1])), math.radians(float(deg_xyz[2]))), "XYZ")
    if pb.rotation_mode == "QUATERNION":
        pb.rotation_quaternion = eul.to_quaternion()
    elif pb.rotation_mode == "AXIS_ANGLE":
        q = eul.to_quaternion()
        axis, angle = q.to_axis_angle()
        pb.rotation_axis_angle = (angle, axis.x, axis.y, axis.z)
    else:
        pb.rotation_euler = eul


def _resolve_armature(armature_name="", active_obj=None):
    if armature_name:
        obj = bpy.data.objects.get(armature_name)
        if obj is not None and obj.type == "ARMATURE":
            return obj
    obj = active_obj
    if obj is None:
        vl = bpy.context.view_layer
        obj = vl.objects.active if vl else None
    if obj is not None:
        if obj.type == "ARMATURE":
            return obj
        rig_name = _suggest_rig_for(obj)
        if rig_name:
            rig = bpy.data.objects.get(rig_name)
            if rig is not None:
                return rig
    for o in bpy.data.objects:
        if o.type == "ARMATURE":
            return o
    return None


def _serialize_pose_bone(pb, active_bone_name):
    return {
        "name": pb.name,
        "parent": pb.parent.name if pb.parent else None,
        "category": _classify_bone_pt(pb.name),
        "selected": bool(getattr(pb, "select", False)),
        "active": bool(active_bone_name and pb.name == active_bone_name),
        "rotation_mode": pb.rotation_mode,
        "location": [round(float(v), 3) for v in pb.location],
        "rotation_deg": _get_bone_rot_deg(pb),
        "scale": [round(float(v), 3) for v in pb.scale],
    }


def _get_rig_summary(active_obj):
    arm = _resolve_armature("", active_obj)
    armatures = [o.name for o in bpy.data.objects if o.type == "ARMATURE"]
    if arm is None or not arm.pose:
        return {
            "has_rig": False,
            "armature": None,
            "armatures": armatures,
            "mode": getattr(bpy.context, "mode", "OBJECT"),
            "show_in_front": False,
            "pose_position": "POSE",
            "bone_count": 0,
            "active_bone": None,
            "active_bone_info": None,
            "bones": [],
        }

    act_b = arm.data.bones.active if arm.data else None
    act_b_name = act_b.name if act_b else None
    bones_out = [_serialize_pose_bone(pb, act_b_name) for pb in arm.pose.bones]
    act_pb = arm.pose.bones.get(act_b_name) if act_b_name else None

    return {
        "has_rig": True,
        "armature": arm.name,
        "armatures": armatures,
        "mode": arm.mode,
        "show_in_front": bool(getattr(arm, "show_in_front", False)),
        "pose_position": getattr(arm.data, "pose_position", "POSE") if arm.data else "POSE",
        "bone_count": len(bones_out),
        "active_bone": act_b_name,
        "active_bone_info": _serialize_pose_bone(act_pb, act_b_name) if act_pb else None,
        "bones": bones_out,
    }


def _ensure_armature_mode(arm, desired_mode="POSE"):
    vl = bpy.context.view_layer
    if vl.objects.active != arm:
        try:
            if vl.objects.active and vl.objects.active.mode != "OBJECT":
                bpy.ops.object.mode_set(mode="OBJECT")
        except Exception:
            pass
        for o in vl.objects:
            try:
                o.select_set(False)
            except Exception:
                pass
        arm.hide_viewport = False
        try:
            arm.hide_set(False, view_layer=vl)
        except Exception:
            pass
        arm.select_set(True, view_layer=vl)
        vl.objects.active = arm

    if arm.mode != desired_mode:
        override = _find_override_context("VIEW_3D")
        if override:
            with bpy.context.temp_override(**override):
                bpy.ops.object.mode_set(mode=desired_mode)
        else:
            bpy.ops.object.mode_set(mode=desired_mode)


def _rig_set_mode(payload):
    mode = (payload.get("mode") or "POSE").upper().strip()
    if mode not in ("OBJECT", "POSE"):
        return {"ok": False, "error": f"Modo inválido para rig: '{mode}'. Use OBJECT ou POSE."}
    arm = _resolve_armature((payload.get("armature") or "").strip())
    if arm is None:
        return {"ok": False, "error": "Nenhuma Armação (Armature) encontrada na cena. Importe um personagem rigado primeiro."}
    try:
        _ensure_armature_mode(arm, mode)
        return {
            "ok": True,
            "armature": arm.name,
            "mode": arm.mode,
            "message": f"Armação '{arm.name}' colocada em Modo {'Pose (Ossos)' if arm.mode == 'POSE' else 'Objeto'}.",
            "state": _get_blender_state(),
        }
    except Exception as e:
        return {"ok": False, "error": f"Não foi possível mudar o modo da Armação '{arm.name}': {e}"}


def _rig_toggle_xray(payload):
    arm = _resolve_armature((payload.get("armature") or "").strip())
    if arm is None:
        return {"ok": False, "error": "Nenhuma Armação (Armature) encontrada na cena."}
    if "pose_position" in payload:
        pos = str(payload["pose_position"]).upper()
        if pos in ("POSE", "REST"):
            arm.data.pose_position = pos
            bpy.context.view_layer.update()
            return {
                "ok": True,
                "pose_position": pos,
                "message": f"Armação '{arm.name}' alternada para {'Posição de Descanso (Rest)' if pos == 'REST' else 'Posição de Pose (Animada)'}.",
                "state": _get_blender_state(),
            }
    new_val = not bool(arm.show_in_front) if "enabled" not in payload else bool(payload["enabled"])
    arm.show_in_front = new_val
    bpy.context.view_layer.update()
    return {
        "ok": True,
        "show_in_front": new_val,
        "message": f"Ossos na frente (Raio-X) em '{arm.name}' {'ligado' if new_val else 'desligado'}.",
        "state": _get_blender_state(),
    }


def _rig_select_bone(payload):
    bone_name = (payload.get("bone") or "").strip()
    arm = _resolve_armature((payload.get("armature") or "").strip())
    if arm is None:
        return {"ok": False, "error": "Nenhuma Armação (Armature) encontrada na cena."}
    pb = arm.pose.bones.get(bone_name)
    if pb is None:
        return {"ok": False, "error": f"Osso '{bone_name}' não encontrado na Armação '{arm.name}'."}

    try:
        _ensure_armature_mode(arm, "POSE")
    except Exception:
        pass

    for b in arm.pose.bones:
        try:
            b.select = (b.name == bone_name)
        except Exception:
            pass
    if arm.data and arm.data.bones.get(bone_name):
        arm.data.bones.active = arm.data.bones[bone_name]

    bpy.context.view_layer.update()
    info = _serialize_pose_bone(pb, bone_name)
    return {
        "ok": True,
        "armature": arm.name,
        "bone": info,
        "message": f"Osso '{bone_name}' ({info['category']}) selecionado na Armação '{arm.name}'.",
        "state": _get_blender_state(),
    }


def _rig_transform_bone(payload):
    arm = _resolve_armature((payload.get("armature") or "").strip())
    if arm is None:
        return {"ok": False, "error": "Nenhuma Armação (Armature) encontrada na cena."}
    bone_name = (payload.get("bone") or "").strip()
    if not bone_name and arm.data and arm.data.bones.active:
        bone_name = arm.data.bones.active.name
    pb = arm.pose.bones.get(bone_name)
    if pb is None:
        return {"ok": False, "error": "Nenhum osso selecionado. Clique em um osso na lista primeiro."}

    if payload.get("delta_rot_deg") is not None:
        cur = _get_bone_rot_deg(pb)
        d = payload["delta_rot_deg"]
        _set_bone_rot_deg(pb, [cur[0] + float(d[0]), cur[1] + float(d[1]), cur[2] + float(d[2])])
    elif payload.get("rotation_deg") is not None:
        _set_bone_rot_deg(pb, payload["rotation_deg"])

    if payload.get("location") is not None:
        loc = payload["location"]
        pb.location = (float(loc[0]), float(loc[1]), float(loc[2]))

    if payload.get("scale") is not None:
        sc = payload["scale"]
        pb.scale = (float(sc[0]), float(sc[1]), float(sc[2]))

    bpy.context.view_layer.update()
    _push_undo(f"Posar osso {pb.name}")
    info = _serialize_pose_bone(pb, pb.name)
    r = info["rotation_deg"]
    return {
        "ok": True,
        "armature": arm.name,
        "bone": info,
        "message": f"Osso '{pb.name}' ajustado — Rotação: ({r[0]}°, {r[1]}°, {r[2]}°).",
        "state": _get_blender_state(),
    }


def _rig_reset_bone(payload):
    arm = _resolve_armature((payload.get("armature") or "").strip())
    if arm is None:
        return {"ok": False, "error": "Nenhuma Armação (Armature) encontrada na cena."}
    bone_name = (payload.get("bone") or "").strip()
    if not bone_name and arm.data and arm.data.bones.active:
        bone_name = arm.data.bones.active.name
    pb = arm.pose.bones.get(bone_name)
    if pb is None:
        return {"ok": False, "error": "Nenhum osso selecionado para resetar."}

    pb.location = (0.0, 0.0, 0.0)
    pb.rotation_quaternion = (1.0, 0.0, 0.0, 0.0)
    pb.rotation_euler = (0.0, 0.0, 0.0)
    pb.scale = (1.0, 1.0, 1.0)
    bpy.context.view_layer.update()
    _push_undo(f"Resetar osso {pb.name}")
    return {
        "ok": True,
        "bone": _serialize_pose_bone(pb, pb.name),
        "message": f"Osso '{pb.name}' voltou para a posição neutra (0°, 0°, 0°).",
        "state": _get_blender_state(),
    }


def _rig_reset_pose_all(payload):
    if payload.get("confirm") is not True:
        return {
            "ok": False,
            "error": "Reset bloqueado por segurança: confirme antes de zerar a pose completa de todos os ossos.",
        }
    arm = _resolve_armature((payload.get("armature") or "").strip())
    if arm is None:
        return {"ok": False, "error": "Nenhuma Armação (Armature) encontrada na cena."}
    for pb in arm.pose.bones:
        pb.location = (0.0, 0.0, 0.0)
        pb.rotation_quaternion = (1.0, 0.0, 0.0, 0.0)
        pb.rotation_euler = (0.0, 0.0, 0.0)
        pb.scale = (1.0, 1.0, 1.0)
    bpy.context.view_layer.update()
    _push_undo(f"Resetar pose completa {arm.name}")
    return {
        "ok": True,
        "armature": arm.name,
        "bone_count": len(arm.pose.bones),
        "message": f"Pose completa de '{arm.name}' ({len(arm.pose.bones)} ossos) restaurada para a posição neutra.",
        "state": _get_blender_state(),
    }


def _rig_keyframe_bone(payload):
    arm = _resolve_armature((payload.get("armature") or "").strip())
    if arm is None:
        return {"ok": False, "error": "Nenhuma Armação (Armature) encontrada na cena."}
    scope = (payload.get("scope") or "bone").lower().strip()
    scene = bpy.context.scene
    frame = int(payload.get("frame", scene.frame_current))

    if scope == "all":
        bones = list(arm.pose.bones)
    else:
        bone_name = (payload.get("bone") or "").strip()
        if not bone_name and arm.data and arm.data.bones.active:
            bone_name = arm.data.bones.active.name
        pb = arm.pose.bones.get(bone_name)
        if pb is None:
            return {"ok": False, "error": "Selecione um osso na lista antes de gravar o keyframe deste osso."}
        bones = [pb]

    # Grava keyframe ANTES de qualquer frame_set para preservar a pose recém-aplicada!
    for pb in bones:
        pb.keyframe_insert(data_path="location", frame=frame)
        if pb.rotation_mode == "QUATERNION":
            pb.keyframe_insert(data_path="rotation_quaternion", frame=frame)
        elif pb.rotation_mode == "AXIS_ANGLE":
            pb.keyframe_insert(data_path="rotation_axis_angle", frame=frame)
        else:
            pb.keyframe_insert(data_path="rotation_euler", frame=frame)
        pb.keyframe_insert(data_path="scale", frame=frame)

    if arm.animation_data and arm.animation_data.action:
        slot = getattr(arm.animation_data, "action_slot", None)
        for fc in _iter_action_fcurves(arm.animation_data.action, slot=slot):
            try:
                fc.update()
            except Exception:
                pass
    if scene.frame_current != frame:
        scene.frame_set(frame)
    bpy.context.view_layer.update()
    _push_undo(f"Keyframe de pose f{frame}")
    desc = f"pose completa ({len(bones)} ossos)" if scope == "all" else f"osso '{bones[0].name}'"
    return {
        "ok": True,
        "armature": arm.name,
        "frame": frame,
        "bone_count": len(bones),
        "message": f"Keyframe gravado em '{arm.name}' no frame {frame} ({desc}).",
        "state": _get_blender_state(),
    }


# ---------------------------------------------------------------------------
# Módulo 3: Material & Textura Avançado (PBR, Imagens, Presets e Sombreamento)
# ---------------------------------------------------------------------------

def _rgba_to_hex(rgba):
    try:
        r = max(0, min(255, int(round(float(rgba[0]) * 255))))
        g = max(0, min(255, int(round(float(rgba[1]) * 255))))
        b = max(0, min(255, int(round(float(rgba[2]) * 255))))
        return f"#{r:02x}{g:02x}{b:02x}"
    except Exception:
        return "#cccccc"


def _hex_to_rgba(hex_str, fallback=(0.8, 0.8, 0.8, 1.0)):
    s = str(hex_str or "").strip().lstrip("#")
    if len(s) == 6:
        try:
            return (int(s[0:2], 16) / 255.0, int(s[2:4], 16) / 255.0, int(s[4:6], 16) / 255.0, 1.0)
        except Exception:
            pass
    return fallback


def _get_viewport_shading():
    override = _find_override_context("VIEW_3D")
    area = override.get("area")
    if area and area.type == "VIEW_3D":
        try:
            return str(area.spaces.active.shading.type)
        except Exception:
            pass
    return "SOLID"


def _set_viewport_shading_mode(shading_type):
    shading_type = (shading_type or "MATERIAL").upper().strip()
    if shading_type not in ("WIREFRAME", "SOLID", "MATERIAL", "RENDERED"):
        return False
    override = _find_override_context("VIEW_3D")
    area = override.get("area")
    if area and area.type == "VIEW_3D":
        area.spaces.active.shading.type = shading_type
        return True
    return False


def _ensure_bsdf(mat):
    if not getattr(mat, "use_nodes", True):
        mat.use_nodes = True
    nt = mat.node_tree
    if nt is None:
        return None, None
    bsdf = None
    for n in nt.nodes:
        if n.type == "BSDF_PRINCIPLED":
            bsdf = n
            break
    if bsdf is None:
        bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
        bsdf.location = (0, 0)
        out = None
        for n in nt.nodes:
            if n.type == "OUTPUT_MATERIAL":
                out = n
                break
        if out is None:
            out = nt.nodes.new("ShaderNodeOutputMaterial")
            out.location = (300, 0)
        nt.links.new(bsdf.outputs["BSDF"], out.inputs["Surface"])
    return nt, bsdf


def _trace_connected_image(sock):
    if sock is None or not sock.is_linked:
        return None
    node = sock.links[0].from_node
    if node.type == "TEX_IMAGE" and node.image:
        return {
            "name": node.image.name,
            "filepath": bpy.path.abspath(node.image.filepath) if node.image.filepath else node.image.name,
        }
    if node.type == "NORMAL_MAP":
        col_in = node.inputs.get("Color")
        if col_in and col_in.is_linked and col_in.links[0].from_node.type == "TEX_IMAGE":
            img = col_in.links[0].from_node.image
            if img:
                return {
                    "name": img.name,
                    "filepath": bpy.path.abspath(img.filepath) if img.filepath else img.name,
                }
    return None


def _serialize_material(mat):
    nt = getattr(mat, "node_tree", None)
    bsdf = None
    if nt:
        for n in nt.nodes:
            if n.type == "BSDF_PRINCIPLED":
                bsdf = n
                break

    def _fval(name, default):
        if bsdf and name in bsdf.inputs:
            try:
                return round(float(bsdf.inputs[name].default_value), 3)
            except Exception:
                return default
        return default

    base_hex = _rgba_to_hex(bsdf.inputs["Base Color"].default_value) if (bsdf and "Base Color" in bsdf.inputs) else "#cccccc"
    em_hex = _rgba_to_hex(bsdf.inputs["Emission Color"].default_value) if (bsdf and "Emission Color" in bsdf.inputs) else "#000000"

    textures = {}
    if bsdf:
        for ch_key, sock_name in [
            ("base_color", "Base Color"),
            ("roughness", "Roughness"),
            ("metallic", "Metallic"),
            ("normal", "Normal"),
            ("emission", "Emission Color"),
        ]:
            info = _trace_connected_image(bsdf.inputs.get(sock_name))
            if info:
                textures[ch_key] = info

    return {
        "name": mat.name,
        "users": int(mat.users),
        "base_color": base_hex,
        "metallic": _fval("Metallic", 0.0),
        "roughness": _fval("Roughness", 0.5),
        "transmission": _fval("Transmission Weight", 0.0),
        "ior": _fval("IOR", 1.5),
        "alpha": _fval("Alpha", 1.0),
        "coat": _fval("Coat Weight", 0.0),
        "emission_color": em_hex,
        "emission_strength": _fval("Emission Strength", 0.0),
        "textures": textures,
    }


def _get_material_summary(active_obj):
    all_mats = []
    for m in sorted(bpy.data.materials, key=lambda x: x.name.lower()):
        if m.name.startswith("Dots Stroke"):
            continue
        all_mats.append(_serialize_material(m))

    slots = []
    active_mat_info = None
    obj_name = None
    can_have_mat = False

    if active_obj is not None:
        obj_name = active_obj.name
        can_have_mat = active_obj.type in ("MESH", "CURVE", "SURFACE", "META", "FONT", "VOLUME")
        if can_have_mat:
            for idx, sl in enumerate(active_obj.material_slots):
                slots.append({
                    "index": idx,
                    "name": sl.material.name if sl.material else "(Vazio)",
                    "active": idx == active_obj.active_material_index,
                })
            if active_obj.active_material:
                active_mat_info = _serialize_material(active_obj.active_material)

    return {
        "viewport_shading": _get_viewport_shading(),
        "target_object": obj_name,
        "can_have_material": can_have_mat,
        "slots": slots,
        "active_material": active_mat_info,
        "all_materials": all_mats,
        "material_count": len(all_mats),
    }


def _resolve_material_target(payload):
    vl = bpy.context.view_layer
    tname = (payload.get("target") or "").strip()
    obj = bpy.data.objects.get(tname) if tname else (vl.objects.active if vl else None)
    if obj is None:
        return None, "Nenhum objeto selecionado. Selecione um objeto de malha (ex: Cube ou a malha do sapo) primeiro."
    if obj.type not in ("MESH", "CURVE", "SURFACE", "META", "FONT", "VOLUME"):
        return None, f"O objeto '{obj.name}' ({TYPE_LABELS_PT.get(obj.type, obj.type)}) não aceita materiais. Selecione uma Malha (Mesh)."
    return obj, None


def _get_or_create_active_mat(obj, mat_name=""):
    if mat_name:
        m = bpy.data.materials.get(mat_name)
        if m is not None:
            return m
    if obj.active_material is not None:
        return obj.active_material
    m = bpy.data.materials.new(name=f"Mat_{obj.name}")
    if not obj.data.materials:
        obj.data.materials.append(m)
    else:
        obj.active_material = m
    return m


def _mat_set_shading(payload):
    mode = (payload.get("shading") or "MATERIAL").upper().strip()
    labels = {"WIREFRAME": "Aramado (Wireframe)", "SOLID": "Sólido", "MATERIAL": "Material Preview (Texturas)", "RENDERED": "Renderizado"}
    if mode not in labels:
        return {"ok": False, "error": f"Modo de visão inválido: '{mode}'."}
    ok = _set_viewport_shading_mode(mode)
    if not ok:
        return {"ok": False, "error": "Não foi encontrada uma Viewport 3D aberta para mudar o modo de visualização."}
    return {
        "ok": True,
        "shading": mode,
        "message": f"Viewport alterada para modo {labels[mode]}.",
        "state": _get_blender_state(),
    }


def _mat_assign(payload):
    obj, err = _resolve_material_target(payload)
    if err:
        return {"ok": False, "error": err}

    if payload.get("create_new"):
        name = (payload.get("name") or f"Mat_{obj.name}").strip()
        mat = bpy.data.materials.new(name=name)
        _ensure_bsdf(mat)
    else:
        name = (payload.get("material") or "").strip()
        mat = bpy.data.materials.get(name)
        if mat is None:
            return {"ok": False, "error": f"Material '{name}' não encontrado no projeto."}

    if payload.get("new_slot") or not obj.data.materials:
        obj.data.materials.append(mat)
        obj.active_material_index = len(obj.data.materials) - 1
    else:
        obj.active_material = mat

    bpy.context.view_layer.update()
    _push_undo(f"Aplicar material {mat.name}")
    return {
        "ok": True,
        "material": _serialize_material(mat),
        "message": f"Material '{mat.name}' aplicado em '{obj.name}'.",
        "state": _get_blender_state(),
    }


def _mat_update(payload):
    obj, err = _resolve_material_target(payload)
    if err:
        return {"ok": False, "error": err}

    mat = _get_or_create_active_mat(obj, (payload.get("material") or "").strip())
    nt, bsdf = _ensure_bsdf(mat)
    if bsdf is None:
        return {"ok": False, "error": f"O material '{mat.name}' não possui nó Principled BSDF."}

    if "base_color" in payload and "Base Color" in bsdf.inputs:
        bsdf.inputs["Base Color"].default_value = _hex_to_rgba(payload["base_color"])
    if "metallic" in payload and "Metallic" in bsdf.inputs:
        bsdf.inputs["Metallic"].default_value = max(0.0, min(1.0, float(payload["metallic"])))
    if "roughness" in payload and "Roughness" in bsdf.inputs:
        bsdf.inputs["Roughness"].default_value = max(0.0, min(1.0, float(payload["roughness"])))
    if "transmission" in payload and "Transmission Weight" in bsdf.inputs:
        bsdf.inputs["Transmission Weight"].default_value = max(0.0, min(1.0, float(payload["transmission"])))
    if "ior" in payload and "IOR" in bsdf.inputs:
        bsdf.inputs["IOR"].default_value = max(1.0, min(3.0, float(payload["ior"])))
    if "alpha" in payload and "Alpha" in bsdf.inputs:
        bsdf.inputs["Alpha"].default_value = max(0.0, min(1.0, float(payload["alpha"])))
    if "coat" in payload and "Coat Weight" in bsdf.inputs:
        bsdf.inputs["Coat Weight"].default_value = max(0.0, min(1.0, float(payload["coat"])))
    if "emission_color" in payload and "Emission Color" in bsdf.inputs:
        bsdf.inputs["Emission Color"].default_value = _hex_to_rgba(payload["emission_color"], (0, 0, 0, 1))
    if "emission_strength" in payload and "Emission Strength" in bsdf.inputs:
        bsdf.inputs["Emission Strength"].default_value = max(0.0, min(100.0, float(payload["emission_strength"])))

    if payload.get("auto_preview"):
        _set_viewport_shading_mode("MATERIAL")

    bpy.context.view_layer.update()
    _push_undo(f"Atualizar material {mat.name}")
    info = _serialize_material(mat)
    return {
        "ok": True,
        "material": info,
        "message": (
            f"Material '{mat.name}' atualizado em '{obj.name}' — "
            f"Cor {info['base_color']}, Metálico {info['metallic']}, Rugosidade {info['roughness']}, "
            f"Vidro {info['transmission']}, Emissão {info['emission_strength']}."
        ),
        "state": _get_blender_state(),
    }


MATERIAL_PRESETS = {
    "ouro": {"label": "Ouro Polido", "base_color": "#f5c542", "metallic": 1.0, "roughness": 0.18, "transmission": 0.0, "coat": 0.2, "emission_strength": 0.0, "alpha": 1.0},
    "prata": {"label": "Metal / Cromo", "base_color": "#d9e2ec", "metallic": 1.0, "roughness": 0.12, "transmission": 0.0, "coat": 0.1, "emission_strength": 0.0, "alpha": 1.0},
    "vidro": {"label": "Vidro Transparente", "base_color": "#eef9ff", "metallic": 0.0, "roughness": 0.05, "transmission": 1.0, "ior": 1.45, "coat": 0.3, "emission_strength": 0.0, "alpha": 1.0},
    "plastico": {"label": "Plástico Brilhante", "base_color": "#e63946", "metallic": 0.0, "roughness": 0.22, "transmission": 0.0, "coat": 0.6, "emission_strength": 0.0, "alpha": 1.0},
    "borracha": {"label": "Borracha Fosca", "base_color": "#262626", "metallic": 0.0, "roughness": 0.88, "transmission": 0.0, "coat": 0.0, "emission_strength": 0.0, "alpha": 1.0},
    "ceramica": {"label": "Cerâmica Branca", "base_color": "#f5f5f2", "metallic": 0.0, "roughness": 0.15, "transmission": 0.0, "coat": 0.8, "emission_strength": 0.0, "alpha": 1.0},
    "neon_verde": {"label": "Neon Verde", "base_color": "#1aff8c", "metallic": 0.0, "roughness": 0.25, "transmission": 0.0, "emission_color": "#1aff8c", "emission_strength": 6.0, "alpha": 1.0},
    "neon_azul": {"label": "Neon Azul", "base_color": "#00d4ff", "metallic": 0.0, "roughness": 0.25, "transmission": 0.0, "emission_color": "#00d4ff", "emission_strength": 6.0, "alpha": 1.0},
    "neon_laranja": {"label": "Neon Laranja", "base_color": "#ff7b00", "metallic": 0.0, "roughness": 0.25, "transmission": 0.0, "emission_color": "#ff7b00", "emission_strength": 6.0, "alpha": 1.0},
    "madeira": {"label": "Madeira Quente", "base_color": "#8d5524", "metallic": 0.0, "roughness": 0.68, "transmission": 0.0, "coat": 0.15, "emission_strength": 0.0, "alpha": 1.0},
}


def _mat_preset(payload):
    preset_id = (payload.get("preset") or "").lower().strip()
    spec = MATERIAL_PRESETS.get(preset_id)
    if spec is None:
        return {"ok": False, "error": f"Preset de material desconhecido: '{preset_id}'."}
    merged = dict(spec)
    merged["target"] = payload.get("target", "")
    merged["auto_preview"] = bool(payload.get("auto_preview", True))
    res = _mat_update(merged)
    if res.get("ok"):
        res["message"] = f"Preset '{spec['label']}' aplicado no material '{res['material']['name']}'."
    return res


def _mat_texture(payload):
    obj, err = _resolve_material_target(payload)
    if err:
        return {"ok": False, "error": err}

    channel = (payload.get("channel") or "base_color").lower().strip()
    ch_map = {
        "base_color": ("Base Color", "sRGB", "Cor Base"),
        "roughness": ("Roughness", "Non-Color", "Rugosidade"),
        "metallic": ("Metallic", "Non-Color", "Metálico"),
        "normal": ("Normal", "Non-Color", "Normal Map (Relevo)"),
        "emission": ("Emission Color", "sRGB", "Emissão (Brilho)"),
    }
    if channel not in ch_map:
        return {"ok": False, "error": f"Canal de textura desconhecido: '{channel}'."}

    sock_name, colorspace, ch_label = ch_map[channel]
    mat = _get_or_create_active_mat(obj, (payload.get("material") or "").strip())
    nt, bsdf = _ensure_bsdf(mat)
    sock = bsdf.inputs.get(sock_name)
    if sock is None:
        return {"ok": False, "error": f"Entrada '{sock_name}' não encontrada no Principled BSDF."}

    # Remover textura do canal
    if payload.get("remove"):
        for lnk in list(sock.links):
            nt.links.remove(lnk)
        bpy.context.view_layer.update()
        _push_undo(f"Remover textura {channel}")
        return {
            "ok": True,
            "message": f"Textura desconectada do canal {ch_label} no material '{mat.name}'.",
            "state": _get_blender_state(),
        }

    filepath = (payload.get("filepath") or "").strip().strip('"')
    if not filepath:
        return {"ok": False, "error": "Informe o caminho da imagem (.png, .jpg, .webp) para aplicar como textura."}
    if not os.path.isfile(filepath):
        return {"ok": False, "error": f"A imagem de textura não foi encontrada em {filepath}. Confira o caminho ou escolha na aba DIR."}

    try:
        img = bpy.data.images.load(filepath, check_existing=True)
        try:
            img.colorspace_settings.name = colorspace
        except Exception:
            pass

        # Limpa links anteriores neste canal
        for lnk in list(sock.links):
            nt.links.remove(lnk)

        tex_node = nt.nodes.new("ShaderNodeTexImage")
        tex_node.image = img
        tex_node.label = f"MuseTex_{channel}"
        tex_node.location = (-480, -240 * list(ch_map.keys()).index(channel))

        if channel == "normal":
            nm = nt.nodes.new("ShaderNodeNormalMap")
            nm.location = (-200, tex_node.location.y)
            nm.inputs["Strength"].default_value = float(payload.get("strength", 1.0))
            nt.links.new(tex_node.outputs["Color"], nm.inputs["Color"])
            nt.links.new(nm.outputs["Normal"], sock)
        else:
            nt.links.new(tex_node.outputs["Color"], sock)
            if channel == "emission" and "Emission Strength" in bsdf.inputs:
                if float(bsdf.inputs["Emission Strength"].default_value) < 0.1:
                    bsdf.inputs["Emission Strength"].default_value = 2.0

        if payload.get("auto_preview", True):
            _set_viewport_shading_mode("MATERIAL")

        bpy.context.view_layer.update()
        _push_undo(f"Aplicar textura {os.path.basename(filepath)}")
        return {
            "ok": True,
            "channel": channel,
            "filepath": filepath,
            "material": _serialize_material(mat),
            "message": f"Textura '{os.path.basename(filepath)}' aplicada em {ch_label} do material '{mat.name}'.",
            "state": _get_blender_state(),
        }
    except Exception as e:
        return {"ok": False, "error": f"Erro ao carregar imagem de textura: {e}"}


def _mat_delete(payload):
    if payload.get("confirm") is not True:
        return {"ok": False, "error": "Exclusão bloqueada por segurança: confirme antes de excluir um material."}
    name = (payload.get("material") or "").strip()
    mat = bpy.data.materials.get(name)
    if mat is None:
        return {"ok": False, "error": f"Material '{name}' não encontrado no projeto."}
    bpy.data.materials.remove(mat, do_unlink=True)
    bpy.context.view_layer.update()
    _push_undo(f"Excluir material {name}")
    return {
        "ok": True,
        "deleted": name,
        "message": f"Material '{name}' excluído do projeto com confirmação.",
        "state": _get_blender_state(),
    }


# ---------------------------------------------------------------------------
# Módulo 4: Catálogo Universal (2.460 Operadores + 83 Modificadores + Atalhos)
# ---------------------------------------------------------------------------

_OPS_CATALOG_CACHE = None

PT_SYNONYMS = {
    "arredondar": ["bevel", "subdiv", "smooth"],
    "borda": ["bevel", "edge", "loop"],
    "chanfro": ["bevel"],
    "suavizar": ["smooth", "subdiv", "subsurf"],
    "espelhar": ["mirror", "symmetrize"],
    "juntar": ["join", "merge", "boolean"],
    "unir": ["join", "merge", "boolean"],
    "separar": ["separate", "split"],
    "duplicar": ["duplicate"],
    "copiar": ["duplicate", "copy"],
    "apagar": ["delete", "remove"],
    "excluir": ["delete", "remove"],
    "extrusao": ["extrude"],
    "puxar": ["extrude"],
    "girar": ["spin", "rotate"],
    "torno": ["spin", "screw"],
    "garrafa": ["spin", "screw", "solidify", "subsurf"],
    "espessura": ["solidify"],
    "furar": ["boolean", "poke", "inset"],
    "booleano": ["boolean"],
    "cortar": ["bisect", "knife", "loopcut", "rip"],
    "reduzir": ["decimate", "dissolve", "remesh"],
    "poligono": ["decimate", "remesh", "triangulate", "quads"],
    "triangulo": ["triangulate", "tris_convert_to_quads"],
    "origem": ["origin_set"],
    "centralizar": ["origin_set", "snap"],
    "esconder": ["hide"],
    "mostrar": ["reveal", "hide"],
    "luz": ["light"],
    "camera": ["camera"],
    "osso": ["armature", "bone", "pose"],
    "rig": ["armature", "pose", "parent"],
    "animacao": ["action", "keyframe", "nla", "anim"],
    "render": ["render"],
    "salvar": ["save"],
    "abrir": ["open"],
    "importar": ["import"],
    "exportar": ["export"],
    "desfazer": ["undo"],
    "refazer": ["redo"],
    "tecido": ["cloth"],
    "fluido": ["fluid"],
    "particula": ["particle"],
    "texto": ["font", "text"],
    "curva": ["curve"],
    "malha": ["mesh"],
    "uv": ["uv", "unwrap"],
    "textura": ["image", "texture", "pack"],
}

ESSENTIAL_SHORTCUTS_FALLBACK = [
    {"keys": "Shift+A", "op": "wm.call_menu", "props": {"name": "VIEW3D_MT_add"}, "name": "Adicionar Objeto (Menu Add)", "keymap": "3D View"},
    {"keys": "Shift+D", "op": "object.duplicate_move", "props": {}, "name": "Duplicar Objeto", "keymap": "Object Mode"},
    {"keys": "Ctrl+J", "op": "object.join", "props": {}, "name": "Juntar Objetos Selecionados (Join)", "keymap": "Object Mode"},
    {"keys": "Ctrl+A", "op": "object.transform_apply", "props": {"location": False, "rotation": True, "scale": True}, "name": "Aplicar Rotação e Escala", "keymap": "Object Mode"},
    {"keys": "Alt+G", "op": "object.location_clear", "props": {}, "name": "Zerar Posição (Voltar p/ Origem)", "keymap": "Object Mode"},
    {"keys": "Alt+R", "op": "object.rotation_clear", "props": {}, "name": "Zerar Rotação", "keymap": "Object Mode"},
    {"keys": "Alt+S", "op": "object.scale_clear", "props": {}, "name": "Zerar Escala (1,1,1)", "keymap": "Object Mode"},
    {"keys": "H", "op": "object.hide_view_set", "props": {"unselected": False}, "name": "Esconder Selecionado", "keymap": "Object Mode"},
    {"keys": "Alt+H", "op": "object.hide_view_clear", "props": {}, "name": "Mostrar Todos os Escondidos", "keymap": "Object Mode"},
    {"keys": "A", "op": "object.select_all", "props": {"action": "SELECT"}, "name": "Selecionar Todos", "keymap": "Object Mode"},
    {"keys": "Alt+A", "op": "object.select_all", "props": {"action": "DESELECT"}, "name": "Desselecionar Todos", "keymap": "Object Mode"},
    {"keys": "Tab", "op": "object.editmode_toggle", "props": {}, "name": "Alternar Modo Edição (Edit Mode)", "keymap": "Object Mode"},
    {"keys": "Ctrl+B", "op": "mesh.bevel", "props": {"offset": 0.1, "segments": 3}, "name": "Bevel / Arredondar Bordas (Edit Mode)", "keymap": "Mesh"},
    {"keys": "Ctrl+Z", "op": "ed.undo", "props": {}, "name": "Desfazer (Undo)", "keymap": "Window"},
    {"keys": "Ctrl+Shift+Z", "op": "ed.redo", "props": {}, "name": "Refazer (Redo)", "keymap": "Window"},
    {"keys": "Ctrl+S", "op": "wm.save_mainfile", "props": {}, "name": "Salvar Projeto", "keymap": "Window"},
    {"keys": "F12", "op": "render.render", "props": {"use_viewport": True}, "name": "Renderizar Imagem", "keymap": "Screen"},
    {"keys": "Space", "op": "screen.animation_play", "props": {}, "name": "Play / Pause Animação", "keymap": "Frames"},
]


def _get_active_modifiers(active_obj):
    if active_obj is None or not hasattr(active_obj, "modifiers"):
        return []
    out = []
    for mod in active_obj.modifiers:
        out.append({
            "name": mod.name,
            "type": mod.type,
            "show_viewport": bool(mod.show_viewport),
            "show_render": bool(mod.show_render),
        })
    return out


def _format_kmi_keys(kmi):
    parts = []
    if getattr(kmi, "ctrl", False): parts.append("Ctrl")
    if getattr(kmi, "alt", False): parts.append("Alt")
    if getattr(kmi, "shift", False): parts.append("Shift")
    if getattr(kmi, "oskey", False): parts.append("Win")
    t = getattr(kmi, "type", "")
    if t and t != "NONE":
        parts.append(t.title() if len(t) > 2 else t)
    return "+".join(parts)


def _build_shortcut_map():
    sc_map = {}
    wm = getattr(bpy.context, "window_manager", None)
    if wm and getattr(wm, "keyconfigs", None):
        kc = wm.keyconfigs.user or wm.keyconfigs.default
        if kc:
            for km in kc.keymaps:
                for kmi in km.keymap_items:
                    if not kmi.active or not kmi.idname:
                        continue
                    keys = _format_kmi_keys(kmi)
                    if keys and kmi.idname not in sc_map:
                        sc_map[kmi.idname] = keys
    for fb in ESSENTIAL_SHORTCUTS_FALLBACK:
        sc_map.setdefault(fb["op"], fb["keys"])
    return sc_map


def _ensure_ops_catalog():
    global _OPS_CATALOG_CACHE
    if _OPS_CATALOG_CACHE is not None:
        return _OPS_CATALOG_CACHE

    sc_map = _build_shortcut_map()
    entries = []
    modules = sorted([m for m in dir(bpy.ops) if not m.startswith("_")])
    for mod_name in modules:
        mod = getattr(bpy.ops, mod_name, None)
        if mod is None:
            continue
        for fn_name in dir(mod):
            if fn_name.startswith("_"):
                continue
            op_id = f"{mod_name}.{fn_name}"
            name = fn_name.replace("_", " ").title()
            desc = ""
            try:
                rna = getattr(mod, fn_name).get_rna_type()
                if rna.name:
                    name = rna.name
                desc = getattr(rna, "description", "") or ""
            except Exception:
                pass
            entries.append({
                "id": op_id,
                "module": mod_name,
                "name": str(name),
                "description": str(desc),
                "shortcut": sc_map.get(op_id, ""),
            })
    _OPS_CATALOG_CACHE = {"modules": modules, "ops": entries}
    return _OPS_CATALOG_CACHE


def _inspect_op_params(op_id):
    if "." not in op_id:
        return []
    mod_name, fn_name = op_id.split(".", 1)
    mod = getattr(bpy.ops, mod_name, None)
    fn = getattr(mod, fn_name, None) if mod else None
    if fn is None:
        return []
    params = []
    try:
        rna = fn.get_rna_type()
        for prop in rna.properties:
            if prop.identifier == "rna_type" or prop.is_hidden or prop.is_readonly:
                continue
            ptype = prop.type
            if ptype not in ("BOOLEAN", "INT", "FLOAT", "STRING", "ENUM"):
                continue
            if getattr(prop, "array_length", 0) > 0:
                continue
            item = {
                "id": prop.identifier,
                "name": prop.name or prop.identifier,
                "type": ptype,
                "description": prop.description or "",
            }
            try:
                if ptype == "BOOLEAN":
                    item["default"] = bool(prop.default)
                elif ptype == "INT":
                    item["default"] = int(prop.default)
                elif ptype == "FLOAT":
                    item["default"] = round(float(prop.default), 4)
                elif ptype == "STRING":
                    item["default"] = str(prop.default or "")
                elif ptype == "ENUM":
                    item["default"] = str(prop.default or "")
                    item["items"] = [{"id": e.identifier, "name": e.name} for e in prop.enum_items[:40]]
            except Exception:
                item["default"] = ""
            params.append(item)
            if len(params) >= 16:
                break
    except Exception:
        pass
    return params


def _catalog_search_ops(payload):
    cat = _ensure_ops_catalog()
    q_raw = (payload.get("q") or "").strip().lower()
    module_filter = (payload.get("module") or "").strip().lower()
    limit = max(1, min(int(payload.get("limit", 60)), 150))

    # Expande busca usando sinônimos em português
    tokens = [t for t in q_raw.split() if t]
    expanded_groups = []
    for tok in tokens:
        alts = {tok}
        for pt_key, en_list in PT_SYNONYMS.items():
            if tok in pt_key or pt_key in tok:
                alts.update(en_list)
        expanded_groups.append(alts)

    results = []
    for op in cat["ops"]:
        if module_filter and op["module"] != module_filter:
            continue
        if expanded_groups:
            hay = f"{op['id']} {op['name']} {op['description']} {op['shortcut']}".lower()
            if not all(any(alt in hay for alt in grp) for grp in expanded_groups):
                continue
        results.append(op)
        if len(results) >= limit:
            break

    return {
        "ok": True,
        "total_catalog_ops": len(cat["ops"]),
        "modules": cat["modules"],
        "count": len(results),
        "ops": results,
    }


def _catalog_op_params(payload):
    op_id = (payload.get("op") or "").strip()
    params = _inspect_op_params(op_id)
    return {"ok": True, "op": op_id, "params": params}


def _catalog_modifiers(payload):
    q = (payload.get("q") or "").strip().lower()
    alts = {q} if q else set()
    for pt_key, en_list in PT_SYNONYMS.items():
        if q and (q in pt_key or pt_key in q):
            alts.update(en_list)

    mods = []
    for item in bpy.types.Modifier.bl_rna.properties["type"].enum_items:
        entry = {
            "type": item.identifier,
            "name": item.name,
            "description": item.description or "",
        }
        if alts:
            hay = f"{entry['type']} {entry['name']} {entry['description']}".lower()
            if not any(a in hay for a in alts):
                continue
        mods.append(entry)
    return {
        "ok": True,
        "total": len(bpy.types.Modifier.bl_rna.properties["type"].enum_items),
        "count": len(mods),
        "modifiers": mods,
    }


def _catalog_modifier_add(payload):
    mod_type = (payload.get("type") or "").upper().strip()
    vl = bpy.context.view_layer
    obj = vl.objects.active if vl else None
    if obj is None or not hasattr(obj, "modifiers"):
        return {"ok": False, "error": "Selecione um objeto compatível (ex: Malha ou Curva) antes de adicionar um modificador."}
    try:
        mod = obj.modifiers.new(name=mod_type.title(), type=mod_type)
        if mod is None:
            return {"ok": False, "error": f"O objeto '{obj.name}' ({TYPE_LABELS_PT.get(obj.type, obj.type)}) não suporta o modificador '{mod_type}'."}
        bpy.context.view_layer.update()
        _push_undo(f"Adicionar modificador {mod_type}")
        return {
            "ok": True,
            "modifier": mod.name,
            "type": mod.type,
            "message": f"Modificador '{mod.name}' ({mod.type}) adicionado em '{obj.name}'.",
            "state": _get_blender_state(),
        }
    except Exception as e:
        return {"ok": False, "error": f"Não foi possível adicionar o modificador '{mod_type}' em '{obj.name}': {e}"}


def _catalog_modifier_manage(payload):
    action = (payload.get("action") or "").lower().strip()
    mod_name = (payload.get("name") or "").strip()
    vl = bpy.context.view_layer
    obj = vl.objects.active if vl else None
    if obj is None or not hasattr(obj, "modifiers"):
        return {"ok": False, "error": "Nenhum objeto selecionado."}
    mod = obj.modifiers.get(mod_name)
    if mod is None:
        return {"ok": False, "error": f"Modificador '{mod_name}' não encontrado em '{obj.name}'."}

    if action == "toggle":
        mod.show_viewport = not mod.show_viewport
        bpy.context.view_layer.update()
        _push_undo(f"Alternar modificador {mod_name}")
        return {
            "ok": True,
            "message": f"Modificador '{mod_name}' em '{obj.name}' {'ativado' if mod.show_viewport else 'desativado'} na viewport.",
            "state": _get_blender_state(),
        }
    if action == "apply":
        if payload.get("confirm") is not True:
            return {"ok": False, "error": "Aplicar modificador é permanente na malha: confirme antes de aplicar."}
        try:
            override = _find_override_context("VIEW_3D")
            with bpy.context.temp_override(**override):
                bpy.ops.object.modifier_apply(modifier=mod_name)
            bpy.context.view_layer.update()
            _push_undo(f"Aplicar modificador {mod_name}")
            return {
                "ok": True,
                "message": f"Modificador '{mod_name}' aplicado permanentemente na malha de '{obj.name}'.",
                "state": _get_blender_state(),
            }
        except Exception as e:
            return {"ok": False, "error": f"Erro ao aplicar modificador '{mod_name}': {e}"}
    if action == "remove":
        if payload.get("confirm") is not True:
            return {"ok": False, "error": "Exclusão bloqueada por segurança: confirme antes de remover um modificador."}
        obj.modifiers.remove(mod)
        bpy.context.view_layer.update()
        _push_undo(f"Remover modificador {mod_name}")
        return {
            "ok": True,
            "message": f"Modificador '{mod_name}' removido de '{obj.name}'.",
            "state": _get_blender_state(),
        }
    return {"ok": False, "error": f"Ação de modificador inválida: '{action}'."}


def _catalog_shortcuts(payload):
    q = (payload.get("q") or "").strip().lower()
    limit = max(1, min(int(payload.get("limit", 80)), 200))
    items = []
    seen = set()

    # Primeiro os atalhos essenciais (com nomes claros em PT-BR!)
    for fb in ESSENTIAL_SHORTCUTS_FALLBACK:
        key_id = (fb["keys"], fb["op"])
        seen.add(key_id)
        items.append(dict(fb))

    # Depois lê a tabela real de keyconfigs do Blender GUI
    wm = getattr(bpy.context, "window_manager", None)
    if wm and getattr(wm, "keyconfigs", None):
        kc = wm.keyconfigs.user or wm.keyconfigs.default
        if kc:
            for km in kc.keymaps:
                for kmi in km.keymap_items:
                    if not kmi.active or not kmi.idname:
                        continue
                    keys = _format_kmi_keys(kmi)
                    if not keys:
                        continue
                    key_id = (keys, kmi.idname)
                    if key_id in seen:
                        continue
                    seen.add(key_id)
                    items.append({
                        "keys": keys,
                        "op": kmi.idname,
                        "props": {},
                        "name": kmi.name or kmi.idname,
                        "keymap": km.name,
                    })

    if q:
        alts = {q}
        for pt_key, en_list in PT_SYNONYMS.items():
            if q in pt_key or pt_key in q:
                alts.update(en_list)
        filtered = []
        for it in items:
            hay = f"{it['keys']} {it['op']} {it['name']} {it['keymap']}".lower()
            if any(a in hay for a in alts):
                filtered.append(it)
        items = filtered

    return {
        "ok": True,
        "total": len(seen),
        "count": len(items[:limit]),
        "shortcuts": items[:limit],
    }


def _handle_on_main_thread(action, payload):
    if action == "health":
        return _get_blender_state()
    if action == "menu":
        menu_id = payload.get("menu_id", "TOPBAR_MT_file")
        depth = int(payload.get("depth", 2))
        data = _introspect_menu(menu_id, depth=depth)
        return {"ok": True, "menu": data}
    if action == "list_menus":
        return {"ok": True, "menus": _list_menus(payload.get("q", ""))}
    if action == "op":
        return _execute_operator(payload)
    if action == "prop_toggle":
        return _execute_prop_toggle(payload)
    if action == "exec_py":
        return _execute_python(payload)
    if action == "viewport":
        return _capture_viewport(payload)
    if action == "render_live":
        return _render_live(payload)
    if action == "select":
        return _select_object(payload)
    if action == "toggle_visibility":
        return _toggle_visibility(payload)
    if action == "transform":
        return _transform_object(payload)
    if action == "delete":
        return _delete_object(payload)
    if action == "camera_set":
        return _set_camera(payload)
    if action == "camera_look_at":
        return _camera_look_at(payload)
    if action == "timeline":
        return _timeline_control(payload)
    if action == "save_project":
        return _save_project(payload)
    if action == "action_set":
        return _set_action(payload)
    if action == "action_new":
        return _new_action(payload)
    if action == "action_clear":
        return _clear_action(payload)
    if action == "action_delete":
        return _delete_action(payload)
    if action == "action_purge_orphans":
        return _purge_orphan_actions(payload)
    if action == "keyframe_insert":
        return _insert_keyframe(payload)
    if action == "keyframe_delete":
        return _delete_keyframe(payload)
    if action == "keyframe_jump":
        return _jump_keyframe(payload)
    if action == "quick_tool":
        return _apply_quick_tool(payload)
    if action == "recipe":
        return _run_recipe(payload)
    if action == "nla_build":
        return _nla_build_sequence(payload)
    if action == "nla_clear":
        return _nla_clear(payload)
    if action == "nla_toggle":
        return _nla_toggle_use(payload)
    if action == "rig_mode":
        return _rig_set_mode(payload)
    if action == "rig_xray":
        return _rig_toggle_xray(payload)
    if action == "rig_bone_select":
        return _rig_select_bone(payload)
    if action == "rig_bone_transform":
        return _rig_transform_bone(payload)
    if action == "rig_bone_reset":
        return _rig_reset_bone(payload)
    if action == "rig_pose_reset_all":
        return _rig_reset_pose_all(payload)
    if action == "rig_bone_keyframe":
        return _rig_keyframe_bone(payload)
    if action == "mat_shading":
        return _mat_set_shading(payload)
    if action == "mat_assign":
        return _mat_assign(payload)
    if action == "mat_update":
        return _mat_update(payload)
    if action == "mat_preset":
        return _mat_preset(payload)
    if action == "mat_texture":
        return _mat_texture(payload)
    if action == "mat_delete":
        return _mat_delete(payload)
    if action == "catalog_ops":
        return _catalog_search_ops(payload)
    if action == "catalog_op_params":
        return _catalog_op_params(payload)
    if action == "catalog_modifiers":
        return _catalog_modifiers(payload)
    if action == "catalog_modifier_add":
        return _catalog_modifier_add(payload)
    if action == "catalog_modifier_manage":
        return _catalog_modifier_manage(payload)
    if action == "catalog_shortcuts":
        return _catalog_shortcuts(payload)
    return {"ok": False, "error": f"Ação desconhecida: {action}"}


def _dispatch_to_main(action, payload, timeout=20.0):
    done = threading.Event()
    holder = {}
    _cmd_queue.put((action, payload, done, holder))
    if not done.wait(timeout=timeout):
        return {
            "ok": False,
            "error": "O Blender demorou mais que o esperado para responder (pode estar renderizando ou com um diálogo aberto).",
        }
    return holder.get("response", {"ok": False, "error": "Resposta vazia da ponte do Blender."})


def _poll_queue():
    try:
        while True:
            action, payload, done, holder = _cmd_queue.get_nowait()
            try:
                holder["response"] = _handle_on_main_thread(action, payload)
            except Exception as e:
                holder["response"] = {
                    "ok": False,
                    "error": str(e),
                    "traceback": traceback.format_exc(),
                }
            finally:
                done.set()
    except queue.Empty:
        pass
    return 0.05


# ---------------------------------------------------------------------------
# Servidor HTTP leve em thread daemon
# ---------------------------------------------------------------------------

class _BridgeHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send_json(self, data, status=200):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)
        path = parsed.path

        if path == "/health":
            self._send_json(_dispatch_to_main("health", {}))
            return

        if path.startswith("/menu/"):
            menu_id = path[len("/menu/"):].strip("/")
            depth = int(qs.get("depth", ["2"])[0])
            self._send_json(_dispatch_to_main("menu", {"menu_id": menu_id, "depth": depth}))
            return

        if path == "/menus/list":
            q = qs.get("q", [""])[0]
            self._send_json(_dispatch_to_main("list_menus", {"q": q}))
            return

        if path == "/catalog/ops":
            self._send_json(_dispatch_to_main("catalog_ops", {
                "q": qs.get("q", [""])[0],
                "module": qs.get("module", [""])[0],
                "limit": int(qs.get("limit", ["60"])[0]),
            }))
            return

        if path == "/catalog/op_params":
            self._send_json(_dispatch_to_main("catalog_op_params", {"op": qs.get("op", [""])[0]}))
            return

        if path == "/catalog/modifiers":
            self._send_json(_dispatch_to_main("catalog_modifiers", {"q": qs.get("q", [""])[0]}))
            return

        if path == "/catalog/shortcuts":
            self._send_json(_dispatch_to_main("catalog_shortcuts", {
                "q": qs.get("q", [""])[0],
                "limit": int(qs.get("limit", ["80"])[0]),
            }))
            return

        self._send_json({"ok": False, "error": f"Rota GET não encontrada: {path}"}, status=404)

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception:
            self._send_json({"ok": False, "error": "Dados JSON inválidos na requisição."}, status=400)
            return

        route_map = {
            "/op": ("op", 30.0),
            "/prop_toggle": ("prop_toggle", 10.0),
            "/exec_py": ("exec_py", 30.0),
            "/scene/viewport": ("viewport", 30.0),
            "/scene/render": ("render_live", 180.0),
            "/scene/select": ("select", 10.0),
            "/scene/toggle_visibility": ("toggle_visibility", 10.0),
            "/scene/transform": ("transform", 10.0),
            "/scene/delete": ("delete", 10.0),
            "/scene/camera/set": ("camera_set", 10.0),
            "/scene/camera/look_at": ("camera_look_at", 10.0),
            "/scene/timeline": ("timeline", 10.0),
            "/scene/save": ("save_project", 20.0),
            "/scene/action/set": ("action_set", 15.0),
            "/scene/action/new": ("action_new", 10.0),
            "/scene/action/clear": ("action_clear", 10.0),
            "/scene/action/delete": ("action_delete", 15.0),
            "/scene/action/purge_orphans": ("action_purge_orphans", 15.0),
            "/scene/keyframe/insert": ("keyframe_insert", 15.0),
            "/scene/keyframe/delete": ("keyframe_delete", 15.0),
            "/scene/keyframe/jump": ("keyframe_jump", 10.0),
            "/scene/tool": ("quick_tool", 20.0),
            "/scene/recipe": ("recipe", 180.0),
            "/scene/nla/build": ("nla_build", 20.0),
            "/scene/nla/clear": ("nla_clear", 15.0),
            "/scene/nla/toggle": ("nla_toggle", 10.0),
            "/scene/rig/mode": ("rig_mode", 10.0),
            "/scene/rig/xray": ("rig_xray", 10.0),
            "/scene/rig/bone/select": ("rig_bone_select", 10.0),
            "/scene/rig/bone/transform": ("rig_bone_transform", 10.0),
            "/scene/rig/bone/reset": ("rig_bone_reset", 10.0),
            "/scene/rig/pose/reset_all": ("rig_pose_reset_all", 15.0),
            "/scene/rig/pose/keyframe": ("rig_bone_keyframe", 15.0),
            "/scene/material/shading": ("mat_shading", 10.0),
            "/scene/material/assign": ("mat_assign", 10.0),
            "/scene/material/update": ("mat_update", 15.0),
            "/scene/material/preset": ("mat_preset", 15.0),
            "/scene/material/texture": ("mat_texture", 20.0),
            "/scene/material/delete": ("mat_delete", 15.0),
            "/catalog/modifier/add": ("catalog_modifier_add", 15.0),
            "/catalog/modifier/manage": ("catalog_modifier_manage", 15.0),
        }
        entry = route_map.get(path)
        if entry:
            action, timeout = entry
            self._send_json(_dispatch_to_main(action, payload, timeout=timeout))
            return

        self._send_json({"ok": False, "error": f"Rota POST não encontrada: {path}"}, status=404)


class _ReuseThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True


def start_bridge():
    if getattr(bpy, "_musecontrol_bridge_started", False):
        print(f"[MuseControl] Ponte já está ativa em http://{HOST}:{PORT}")
        return

    server = _ReuseThreadingHTTPServer((HOST, PORT), _BridgeHandler)
    server.daemon_threads = True
    t = threading.Thread(target=server.serve_forever, daemon=True, name="MuseControlBridge")
    t.start()

    bpy.app.timers.register(_poll_queue, first_interval=0.05, persistent=True)
    bpy._musecontrol_bridge_started = True
    bpy._musecontrol_bridge_server = server
    print(f"[MuseControl] Ponte Blender Live v8 (Completo: NLA + Rig + Materiais + Catálogo Universal) ativa em http://{HOST}:{PORT}")


if __name__ == "__main__":
    start_bridge()
