"""Canal WebSocket para clientes graficos externos (Godot): `hrdash --stream`.

`StreamHost` tiene la misma interfaz que `glview.GLHost` (start / alive / push / drain / stop y
`error`), asi que `cmd_3d` lo usa sin tocar el motor: en vez de lanzar una ventana OpenGL en un
proceso hijo, sirve el mismo snapshot por WebSocket en 127.0.0.1 y recoge los mensajes del cliente.
Los dos clientes (la ventana OpenGL y Godot) hablan el mismo protocolo (`proto.py`); cada arreglo
de BLE, FIT o plan se hace una vez, en el motor.

Contrato (aditivo; un cambio incompatible sube `proto.PROTOCOL`):

  motor -> cliente (un JSON por mensaje)
    {"hello": {"protocol": N, "views": [...], "app": "hrdash"}}   al conectar
    snapshot (el dict de `proto.build_snapshot` mas `version`)    a 1 Hz (2 Hz en el menu)
    {"summary": {...}}                                            al salir, tras exportar (no con `discard`): metricas,
                                                                  zonas, bloques, carrera, serie para graficos y rutas
                                                                  (`summary_dict`; lo pinta la pantalla de resumen)

  cliente -> motor
    {"hello": {"client": "godot", "views": [...]}}   el motor cuenta la ventana como abierta
    {"key": "q|discard|x|s|space"}, {"views": [...]}, {"zoom": ...}
                                                     (`q` sale y graba; `discard` sale sin grabar nada)
    {"pos": {"lat", "lon", "alt"}}                   por donde va en el mapa (1 Hz; va al FIT)
    {"ui": {"act": "<id>"}}                          acciones del menu (`Engine.handle_ui`)

El servidor corre en un hilo propio con su bucle de asyncio: el motor (asyncio en el hilo
principal) nunca espera a la red. Aguanta sin cliente (el motor sigue muestreando), con varios
clientes y con clientes que se caen; al conectar, el cliente recibe de inmediato el ultimo
snapshot, para que el menu aparezca sin esperar al siguiente tick.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
import queue
import threading
import time

from . import proto

DEFAULT_PORT = 8765
SEND_TIMEOUT = 1.0               # un cliente que no lee no frena al motor ni a los demas


class StreamHost:
    """Servidor WebSocket local con la interfaz de `GLHost` (ver el docstring del modulo)."""

    keeps_open = True            # cmd_3d no lo cierra antes de exportar: el resumen sale por aqui
    label = "stream"

    def __init__(self, port: int = DEFAULT_PORT, views=(), bind: str = "127.0.0.1"):
        self.port = int(port)
        self.bind = bind
        self.views = list(views)
        self.error = ""
        self.dual = False
        self.client_views: list = []         # vistas que declara el ultimo `hello` del cliente
        self.label = f"stream ws://{bind}:{self.port}"
        self._thread = None
        self._loop = None
        self._stop_evt = None
        self._clients: set = set()
        self._inbox: queue.SimpleQueue = queue.SimpleQueue()
        self._ready = threading.Event()
        self._last = None                    # ultimo snapshot serializado
        self._version = 0

    # ------------------------------------------------------------ ciclo de vida
    def start(self) -> bool:
        """Levanta el servidor; False si falta `websockets` o el puerto esta ocupado."""
        try:
            import websockets  # noqa: F401
        except Exception:  # noqa: BLE001 - el extra es opcional: avisar como instalarlo
            self.error = '--stream necesita websockets: pip install -e ".[stream]"'
            return False
        self.stop()
        self.error = ""
        self._ready.clear()
        self._thread = threading.Thread(target=self._run, name="hrdash-stream", daemon=True)
        self._thread.start()
        self._ready.wait(5.0)
        return self.alive() and not self.error

    def alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def stop(self) -> None:
        loop, evt, thread = self._loop, self._stop_evt, self._thread
        self._thread = None
        if loop is not None and evt is not None:
            try:
                loop.call_soon_threadsafe(evt.set)
            except RuntimeError:             # el bucle ya estaba cerrado
                pass
        if thread is not None:
            thread.join(timeout=2.0)
        self._loop = self._stop_evt = None

    def _run(self) -> None:
        try:
            asyncio.run(self._main())
        except Exception as exc:  # noqa: BLE001 - el servidor no puede tumbar al motor
            self.error = self.error or f"stream: {type(exc).__name__}: {exc}"[:90]
        finally:
            self._ready.set()

    async def _main(self) -> None:
        import websockets
        self._loop = asyncio.get_running_loop()
        self._stop_evt = asyncio.Event()
        try:
            server = await websockets.serve(self._handler, self.bind, self.port)
        except OSError as exc:
            self.error = f"stream: puerto {self.port}: {exc.strerror or exc}"[:90]
            return
        self._ready.set()
        try:
            await self._stop_evt.wait()
        finally:
            server.close()
            await server.wait_closed()

    # ------------------------------------------------------------ conexiones
    async def _handler(self, ws) -> None:
        self._clients.add(ws)
        try:
            await ws.send(proto.encode({"hello": {"protocol": proto.PROTOCOL,
                                                  "views": self.views, "app": "hrdash"}}))
            if self._last is not None:
                await ws.send(self._last)
            async for raw in ws:
                got = proto.decode(raw if isinstance(raw, str) else raw.decode("utf-8", "replace"))
                if not got:
                    continue
                hello = got.get("hello")
                if isinstance(hello, dict):
                    cv = hello.get("views")
                    self.client_views = [v for v in cv if isinstance(v, str)] if isinstance(cv, list) else []
                    self._inbox.put({"win": True, "client": str(hello.get("client") or "")})
                else:
                    self._inbox.put(got)
        except Exception:  # noqa: BLE001 - una desconexion no puede tumbar el motor
            pass
        finally:
            self._clients.discard(ws)

    async def _broadcast(self, text: str) -> None:
        async def one(ws):
            try:
                await asyncio.wait_for(ws.send(text), SEND_TIMEOUT)
            except Exception:  # noqa: BLE001 - un cliente roto o lento se descarta
                self._clients.discard(ws)
        if self._clients:
            await asyncio.gather(*(one(ws) for ws in list(self._clients)))

    # ------------------------------------------------------------ interfaz de GLHost
    def push(self, snap: dict) -> None:
        """Difunde un snapshot sin bloquear: se queda tambien como el ultimo, para quien conecte."""
        self._version += 1
        snap["version"] = self._version
        text = proto.encode(snap)
        self._last = text
        loop = self._loop
        if loop is None or not self.alive():
            return
        try:
            asyncio.run_coroutine_threadsafe(self._broadcast(text), loop)
        except Exception as exc:  # noqa: BLE001
            self.error = f"stream push: {type(exc).__name__}"[:90]

    def drain(self) -> list:
        """Mensajes del cliente desde la ultima vez (sin bloquear)."""
        msgs = []
        try:
            while True:
                msgs.append(self._inbox.get_nowait())
        except queue.Empty:
            pass
        return msgs

    def send_summary(self, summary: dict) -> None:
        """Resumen de sesion a los clientes conectados; espera a que salga antes de cerrar."""
        loop = self._loop
        if loop is None or not self.alive():
            return
        try:
            fut = asyncio.run_coroutine_threadsafe(
                self._broadcast(proto.encode({"summary": summary})), loop)
            fut.result(timeout=SEND_TIMEOUT + 1.0)
            time.sleep(0.3)                  # margen para que el cliente lea el resumen antes del cierre
        except Exception as exc:  # noqa: BLE001 - sin cliente o roto: la sesion ya esta exportada
            self.error = f"stream summary: {type(exc).__name__}"[:90]


SERIES_MAX = 600          # puntos del grafico del resumen: 1 h a 1 Hz son 3600 muestras, el mensaje tiene que ser chico


def _series(samples: list) -> dict:
    """La sesion submuestreada para el grafico del resumen: medias por tramos de `step` segundos (sin contar
    los ceros de potencia/cadencia/velocidad, que son lecturas que faltan, no esfuerzo nulo)."""
    n = len(samples)
    step = max(1, -(-n // SERIES_MAX))
    out = {"step_s": step, "hr": [], "watts": [], "cadence": [], "speed_kmh": []}
    for i in range(0, n, step):
        xs = samples[i:i + step]
        out["hr"].append(round(sum(x.hr for x in xs) / len(xs)))
        for key, attr in (("watts", "watts"), ("cadence", "cadence"), ("speed_kmh", "speed_kmh")):
            vals = [getattr(x, attr) for x in xs if getattr(x, attr)]
            out[key].append(round(sum(vals) / len(vals), 1) if vals else 0)
    for key in ("watts", "cadence", "speed_kmh"):
        if not any(out[key]):
            out[key] = []                     # sin rodillo: no se manda una serie de ceros
    return out


def _race(eng) -> dict | None:
    """Resultado de la carrera (persecucion / scratch / puntos / eliminacion) si se termino; None sin carrera."""
    from . import racelog
    r = getattr(eng, "race", None)
    if r is None:
        return None
    if getattr(r, "state", "") != "finished":
        return {"event": getattr(getattr(r, "spec", None), "event", "persecucion"), "finished": False}
    try:
        rec = racelog.record_from_race(r) if getattr(r, "final_s", None) is not None else racelog.record_from_peloton(r)
    except Exception:  # noqa: BLE001 - el resumen sale igual sin la carrera
        rec = None
    if rec is None:
        return {"event": getattr(getattr(r, "spec", None), "event", "?"), "finished": True}
    rec = {k: v for k, v in rec.items() if k not in ("power", "splits")}
    if getattr(r, "splits", None):
        rec["splits"] = [round(float(x), 2) for x in r.splits]
    rec["finished"] = True
    rec["pb"] = bool(getattr(eng, "race_pb", False))
    return rec


def summary_dict(eng, res: dict) -> dict:
    """Resumen de sesion como mensaje (no hay consola que lo imprima en el cliente): lo pinta la pantalla de
    resumen de Godot. Solo claves nuevas sobre las de siempre (el cliente tolera las que no conoce)."""
    from .export import fit_sport
    sess = eng.session
    cfg = eng.config
    hrmax = int(cfg.computed_hrmax())
    zones = [{"key": z.key, "name": z.name, "lo": int(round(z.low_pct * hrmax / 100.0)),
              "hi": None if z.high_pct >= 999 else int(round(z.high_pct * hrmax / 100.0)), "color": z.color,
              "s": int(sess.zone_seconds[z.idx])} for z in cfg.zones()]
    blocks = [{"label": b["label"], "n": int(b["n"]), "avg_hr": round(b["avg_hr"]), "max_hr": int(b["max_hr"]),
               "avg_w": round(b["avg_w"]), "max_w": int(b["max_w"]), "avg_cad": round(b["avg_cad"]),
               "avg_kmh": round(b["avg_kmh"], 1), "dist_m": int(b["dist_m"]), "kcal": round(b["kcal"], 1),
               "zones": [int(x) for x in b["zones"]]} for b in sess.blocks()]
    v = res.get("validate") or {}
    fit = res.get("fit")
    sport = fit_sport(sess)
    plan = None
    try:
        if getattr(eng, "workout", None) is not None:
            plan = eng.spec.summary()
    except Exception:  # noqa: BLE001
        plan = None
    return {
        "n": int(sess.n), "elapsed_s": int(sess.elapsed_s),
        "avg_hr": float(sess.avg_hr), "max_hr": int(sess.max_hr),
        "avg_watts": float(sess.avg_watts), "max_watts": int(sess.max_watts),
        "total_kcal": float(sess.total_kcal), "dist_km": float(sess.dist_km),
        "wkg": float(sess.wkg),
        "fit": str(fit) if fit else None,
        "csv": str(res.get("csv")) if res.get("csv") else None,
        "fit_error": res.get("fit_error"),
        "validate_ok": bool(v.get("ok")) if v else None,
        # desde el plan 12 (pantalla de resumen)
        "started_at": int(sess.start_ts), "paused_s": int(sess.paused_s),
        "min_hr": int(sess.min_hr), "hrmax": hrmax, "ftp": int(getattr(cfg, "ftp", 0) or 0),
        "avg_cadence": round(float(sess.avg_cadence), 1), "max_cadence": round(float(sess.max_cadence), 1),
        "avg_speed": round(float(sess.avg_speed), 1), "max_speed": round(float(sess.max_speed), 1),
        "dist_estimada": bool(getattr(getattr(eng, "laps", None), "estimada", False)),
        "zones": zones, "blocks": blocks, "plan": plan, "race": _race(eng),
        "series": _series(sess.samples),
        "sport": list(sport), "export_dir": str(Path(fit).parent) if fit else (
            str(Path(res["csv"]).parent) if res.get("csv") else str(cfg.effective_export_dir())),
        "fit_bytes": int(v.get("bytes") or 0) if v else 0,
    }
