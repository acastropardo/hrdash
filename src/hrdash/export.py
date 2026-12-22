"""Exportacion de la sesion: FIT nativo Garmin (+ CSV espejo) con verificacion round-trip."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from .history import Session
from .config import Config

MESG_FILE_ID = 0
MESG_SESSION = 18
MESG_LAP = 19
MESG_RECORD = 20
MESG_ACTIVITY = 34
MESG_SPORT = 12
MESG_DEVICE_INFO = 23

# Deporte del FIT (lo que Strava usa para clasificar la actividad). Con rodillo es ciclismo en rodillo
# (Strava: "Pedaleo" con rodillo, suma a los totales de ciclismo); solo con pulsometro, entrenamiento
# generico. Decision del dueno, 2026-11-22 (plan 12 de hrdash-godot).
SPORT_TRAINER = ('cycling', 'indoor_cycling')
SPORT_HR_ONLY = ('training', 'generic')
# Con recorrido por el mapa del juego: ciclismo virtual, como Zwift. Strava y Garmin dibujan la ruta, y no compite en los
# segmentos de la calle de verdad.
SPORT_MAP = ('cycling', 'virtual_activity')
SEMI = 2 ** 31 / 180.0             # grados -> semicirculos


def fit_sport(session: Session) -> tuple:
    """(sport, sub_sport) del FIT de esta sesion."""
    if not _has_trainer(session):
        return SPORT_HR_ONLY
    return SPORT_MAP if _has_map(session) else SPORT_TRAINER


def _has_map(session: Session) -> bool:
    return any(s.lat is not None for s in session.samples)


def _has_trainer(session: Session) -> bool:
    return session._t["watts"][3] > 0 or session._t["speed_kmh"][3] > 0


def _stamp(session: Session) -> str:
    return datetime.fromtimestamp(session.start_ts).strftime("%Y-%m-%d_%H%M")


def export_csv(session: Session, config: Config, path: Path) -> Path:
    # La columna `bloque` solo aparece si hubo un plan: sin el, el CSV es el de siempre.
    plan = any(s.bloque for s in session.samples)
    mapa = _has_map(session)            # y las de posicion, solo si el juego dijo por donde se iba
    lines = ["epoch,iso,heart_rate,zone_idx,zone,kcal_per_min,watts,cadence_rpm,speed_kmh,distance_m"
             + (",bloque" if plan else "") + (",latitude,longitude,altitude_m" if mapa else "")]
    for s in session.samples:
        zkey = f"Z{s.zone_idx}"
        lines.append(f"{s.epoch},{s.iso},{s.hr},{s.zone_idx},{zkey},{s.kcal_per_min:.4f},"
                     f"{'' if s.watts is None else s.watts},"
                     f"{'' if s.cadence is None else s.cadence},"
                     f"{'' if s.speed_kmh is None else s.speed_kmh},"
                     f"{'' if s.dist_m is None else s.dist_m}"
                     + (("," + (s.bloque or "").replace(",", " ")) if plan else "")
                     + ((",,," if s.lat is None else f",{s.lat:.6f},{s.lon:.6f},{s.alt:.1f}") if mapa else ""))
    path.write_text("\n".join(lines) + "\n")
    return path


def export_fit(session: Session, config: Config, path: Path, sensor_name: str = "HRDash") -> Path:
    """Escribe un archivo FIT tipo actividad (records a 1 Hz + lap + session + activity)."""
    from garmin_fit_sdk import Encoder

    start = int(session.start_ts)
    end = int(session.samples[-1].epoch) if session.samples else start
    dur = max(1, end - start)
    kcal = int(round(session.total_kcal))
    utc_start = datetime.fromtimestamp(start, tz=timezone.utc)
    utc_end = datetime.fromtimestamp(end, tz=timezone.utc)

    enc = Encoder()

    enc.write_mesg({
        'mesg_num': MESG_FILE_ID,
        'type': 'activity',
        'manufacturer': 'development',
        'product': 0,
        'time_created': utc_start,
        'product_name': "HRDash",
    })
    enc.write_mesg({
        'mesg_num': MESG_DEVICE_INFO,
        'timestamp': utc_start,
        'device_index': 'creator',
        'manufacturer': 'development',
        'product': 0,
        'product_name': "HRDash",
    })
    sport, sub_sport = fit_sport(session)
    enc.write_mesg({
        'mesg_num': MESG_SPORT,
        'sport': sport,
        'sub_sport': sub_sport,
        'name': "HRDash rodillo" if sport == 'cycling' else "HRDash",
    })

    last_ts = -1
    tr_data = _has_trainer(session)
    for s in session.samples:
        if s.epoch <= last_ts:             # FIT exige timestamps estrictamente crecientes
            continue
        last_ts = s.epoch
        mesg = {
            'mesg_num': MESG_RECORD,
            'timestamp': datetime.fromtimestamp(s.epoch, tz=timezone.utc),
            'heart_rate': int(s.hr),
            'zone': int(s.zone_idx),
        }
        if tr_data:
            if s.watts:
                mesg['power'] = int(s.watts)
            if s.cadence:
                mesg['cadence'] = int(round(s.cadence))
            if s.speed_kmh:
                mesg['speed'] = s.speed_kmh / 3.6          # m/s (el encoder aplica scale)
            if s.dist_m is not None:
                mesg['distance'] = float(s.dist_m)         # metros
            if s.lat is not None:
                mesg['position_lat'] = int(round(s.lat * SEMI))
                mesg['position_long'] = int(round(s.lon * SEMI))
                mesg['altitude'] = float(s.alt)
        enc.write_mesg(mesg)

    time_in_zone = [float(x) for x in session.zone_seconds]

    # eventos de sesion (start/stop)
    enc.write_mesg({'mesg_num': 21, 'timestamp': utc_start, 'event': 'session', 'event_type': 'start'})
    enc.write_mesg({'mesg_num': 21, 'timestamp': utc_end, 'event': 'session', 'event_type': 'stop'})

    blocks = session.blocks()
    if blocks:
        # Un lap por bloque del plan: los limites son la primera muestra de cada tramo (el primero
        # arranca con la sesion) y la ultima muestra cierra el ultimo.
        bounds = [start] + [b["start"] for b in blocks[1:]] + [max(end, blocks[-1]["end"])]
        for i, b in enumerate(blocks):
            t0, t1 = bounds[i], max(bounds[i] + 1, bounds[i + 1])
            enc.write_mesg({
                'mesg_num': MESG_LAP,
                'message_index': i,
                'timestamp': datetime.fromtimestamp(t1, tz=timezone.utc),
                'sport': sport,
                'sub_sport': sub_sport,
                'event': 'lap',
                'event_type': 0,
                'start_time': datetime.fromtimestamp(t0, tz=timezone.utc),
                'total_elapsed_time': float(t1 - t0),
                'total_timer_time': float(min(t1 - t0, max(1, b["n"]))),   # sin pausas
                'total_calories': int(round(b["kcal"])),
                'avg_heart_rate': int(round(b["avg_hr"])),
                'max_heart_rate': int(b["max_hr"]),
                'min_heart_rate': int(b["min_hr"]),
                'time_in_hr_zone': [float(z) for z in b["zones"]],
                **_block_fields(b, tr_data),
            })
    else:
        enc.write_mesg({
            'mesg_num': MESG_LAP,
            'message_index': 0,
            'timestamp': utc_end,
            'sport': sport,
            'sub_sport': sub_sport,
            'event': 'lap',
            'event_type': 0,
            'start_time': utc_start,
            'total_elapsed_time': float(dur),
            'total_timer_time': float(dur),
            'total_calories': kcal,
            'avg_heart_rate': int(round(session.avg_hr)),
            'max_heart_rate': int(session.max_hr),
            'min_heart_rate': int(session.min_hr),
            'time_in_hr_zone': time_in_zone,
            **_trainer_fields(session, tr_data),
        })

    enc.write_mesg({
        'mesg_num': MESG_SESSION,
        'message_index': 0,
        'timestamp': utc_end,
        'sport': sport,
        'sub_sport': sub_sport,
        'start_time': utc_start,
        'total_elapsed_time': float(dur),
        'total_timer_time': float(max(1, dur - int(session.paused_s))),    # sin pausas
        'num_laps': max(1, len(blocks)),
        'first_lap_index': 0,
        'total_calories': kcal,
        'avg_heart_rate': int(round(session.avg_hr)),
        'max_heart_rate': int(session.max_hr),
        'min_heart_rate': int(session.min_hr),
        'time_in_hr_zone': time_in_zone,
        **_trainer_fields(session, tr_data),
    })

    enc.write_mesg({
        'mesg_num': MESG_ACTIVITY,
        'total_timer_time': float(max(1, dur - int(session.paused_s))),
        'num_sessions': 1,
        'type': 'manual',
        'event': 'activity',
        'event_type': 1,
        'timestamp': utc_end,
    })

    data = enc.close()
    path.write_bytes(data)
    return path


def _block_fields(b: dict, tr_data: bool) -> dict:
    """Potencia/velocidad/cadencia/distancia de un lap por bloque (mismos campos que el de sesion)."""
    if not tr_data:
        return {}
    f = {}
    if b["avg_w"]:
        f['avg_power'] = int(round(b["avg_w"]))
        f['max_power'] = int(b["max_w"])
    if b["avg_kmh"]:
        f['avg_speed'] = round(b["avg_kmh"] / 3.6, 3)
        f['total_distance'] = float(b["dist_m"])
    if b["avg_cad"]:
        f['avg_cadence'] = int(round(b["avg_cad"]))
    return f


def _trainer_fields(session: Session, tr_data: bool) -> dict:
    """Campos de potencia/velocidad/cadencia/distancia para lap y session."""
    if not tr_data:
        return {}
    f = {}
    if session._t["watts"][3] > 0:
        f['avg_power'] = int(round(session.avg_watts))
        f['max_power'] = int(session.max_watts)
    if session._t["speed_kmh"][3] > 0:
        f['avg_speed'] = round(session.avg_speed / 3.6, 3)   # m/s
        f['max_speed'] = round(session.max_speed / 3.6, 3)
        f['total_distance'] = float(session.total_dist_m)    # metros
    if session._t["cadence"][3] > 0:
        f['avg_cadence'] = int(round(session.avg_cadence))
        f['max_cadence'] = int(round(session.max_cadence))
    return f


def validate_fit(path: Path, session: Session) -> dict:
    """Decodifica el FIT recien escrito y comprueba consistencia (round-trip)."""
    from garmin_fit_sdk import Stream, Decoder

    stream = Stream.from_file(str(path))
    messages, errors = Decoder(stream).read(convert_datetimes_to_dates=False,
                                             convert_types_to_strings=False)
    recs = messages.get('record_mesgs', [])
    hrs = [r.get('heart_rate') for r in recs if isinstance(r.get('heart_rate'), (int, float))]
    pows = [r.get('power') for r in recs if isinstance(r.get('power'), (int, float))]
    sess = (messages.get('session_mesgs') or [{}])[0]
    sport_names = fit_sport(session)
    summary = {
        'records': len(recs),
        'samples': session.n,
        'fit_avg_hr': round(sum(hrs) / len(hrs), 1) if hrs else None,
        'app_avg_hr': round(session.avg_hr, 1),
        'fit_max_hr': max(hrs) if hrs else None,
        'app_max_hr': session.max_hr,
        'fit_max_watts': max(pows) if pows else None,
        'app_max_watts': session.max_watts or None,
        'laps': len(messages.get('lap_mesgs', [])),
        'expected_laps': max(1, len(session.blocks())),
        'errors': len(errors),
        'sport': sess.get('sport'),
        'sub_sport': sess.get('sub_sport'),
        'expected_sport': list(sport_names),
        'bytes': path.stat().st_size,
    }
    ok = (summary['records'] == summary['samples']
          and summary['laps'] == summary['expected_laps']
          and summary['fit_max_hr'] == summary['app_max_hr']
          and _sport_ok(summary['sport'], summary['sub_sport'], sport_names)
          and (summary['fit_max_watts'] is None
               or summary['fit_max_watts'] == summary['app_max_watts']))
    summary['ok'] = ok
    return summary


def _sport_ok(sport, sub_sport, want: tuple) -> bool:
    """El deporte decodificado (numero, sin `convert_types_to_strings`) coincide con el pedido."""
    from garmin_fit_sdk import Profile
    types = Profile['types']
    def code(tname, name):
        return next((int(k) for k, v in types[tname].items() if v == name), None)
    return sport == code('sport', want[0]) and sub_sport == code('sub_sport', want[1])


def export_session(session: Session, config: Config, sensor_name: str,
                   out_dir: Path | None = None,
                   with_fit: bool | None = None,
                   with_csv: bool | None = None,
                   suffix: str = "") -> dict:
    """Graba la sesion. Devuelve {'fit': Path|None, 'csv': Path|None, 'validate': dict|None}.

    `suffix`: sufijo del nombre de archivo (p.ej. "_AUTO" o "_RESCATE").
    """
    do_fit = config.export_fit if with_fit is None else with_fit
    do_csv = config.export_csv if with_csv is None else with_csv
    out_dir = out_dir or config.effective_export_dir()
    out_dir.mkdir(parents=True, exist_ok=True)
    base = f"hrdash_{_stamp(session)}{suffix}"

    result = {'fit': None, 'csv': None, 'validate': None}
    if session.n == 0:
        return result
    if do_csv:
        result['csv'] = export_csv(session, config, out_dir / f"{base}.csv")
    if do_fit:
        try:
            result['fit'] = export_fit(session, config, out_dir / f"{base}.fit", sensor_name)
            result['validate'] = validate_fit(result['fit'], session)
        except Exception as e:  # noqa: BLE001 - el CSV ya asegura el respaldo
            result['fit_error'] = str(e)
    return result
