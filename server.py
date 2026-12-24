import asyncio
import os
import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageOps
import websockets

try:
    import vizdoom as vzd
    HAS_VIZDOOM = True
except Exception:
    HAS_VIZDOOM = False

BAYER_8X8 = (np.array([
    [ 0, 32,  8, 40,  2, 34, 10, 42],
    [48, 16, 56, 24, 50, 18, 58, 26],
    [12, 44,  4, 36, 14, 46,  6, 38],
    [60, 28, 52, 20, 62, 30, 54, 22],
    [ 3, 35, 11, 43,  1, 33,  9, 41],
    [51, 19, 59, 27, 49, 17, 57, 25],
    [15, 47,  7, 39, 13, 45,  5, 37],
    [63, 31, 55, 23, 61, 29, 53, 21],
], dtype=np.float32) + 0.5) / 64.0
BAYER_8X8_TILED = np.tile(BAYER_8X8, (64 // 8, 128 // 8))

LATEST_BUTTONS = 0
CLIENTS = set()
PREV_GRAY = None

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
WAD_CANDIDATES = [
    os.path.join(BASE_DIR, "doom.wad"),
    os.path.join(BASE_DIR, "DOOM.WAD"),
    os.path.join(BASE_DIR, "wads", "doom.wad"),
    os.path.join(BASE_DIR, "wads", "DOOM.WAD"),
    "/app/doom.wad",
    "/app/DOOM.WAD",
    os.path.join(BASE_DIR, "doom2.wad"),
    os.path.join(BASE_DIR, "DOOM2.WAD"),
    os.path.join(BASE_DIR, "freedoom1.wad"),
    os.path.join(BASE_DIR, "freedoom2.wad"),
]

DOOM1_MAPS = [
    "E1M1", "E1M2", "E1M3", "E1M4", "E1M5", "E1M6", "E1M7", "E1M8", "E1M9",
    "E2M1", "E2M2", "E2M3", "E2M4", "E2M5", "E2M6", "E2M7", "E2M8", "E2M9",
    "E3M1", "E3M2", "E3M3", "E3M4", "E3M5", "E3M6", "E3M7", "E3M8", "E3M9",
]
DOOM2_MAPS = [f"MAP{i:02d}" for i in range(1, 33)]


def mono_to_ssd1306(mono: np.ndarray) -> bytes:
    out = bytearray(1024)
    idx = 0
    for page in range(8):
        y0 = page * 8
        for x in range(128):
            byte = 0
            for bit in range(8):
                if mono[y0 + bit, x]:
                    byte |= (1 << bit)
            out[idx] = byte
            idx += 1
    return bytes(out)


def status_screen_to_ssd1306(line1: str, line2: str = "") -> bytes:
    img = Image.new("L", (128, 64), 0)
    draw = ImageDraw.Draw(img)
    draw.text((4, 12), line1[:20], fill=255)
    if line2:
        draw.text((4, 32), line2[:20], fill=255)
    mono = np.asarray(img, dtype=np.uint8) > 127
    return mono_to_ssd1306(mono)


def frame_to_ssd1306(rgb: np.ndarray) -> bytes:
    global PREV_GRAY

    img = Image.fromarray(rgb, mode="RGB").convert("L")
    # М'яка авто-експозиція, щоб темні коридори не провалювались у чорне
    img = ImageOps.autocontrast(img, cutoff=2)
    img = img.resize((128, 64), Image.Resampling.LANCZOS)
    img = img.filter(ImageFilter.UnsharpMask(radius=0.9, percent=105, threshold=4))

    gray = np.asarray(img, dtype=np.float32) / 255.0
    gray = np.power(gray, 0.78)

    # Легке згладжування між кадрами проти мерехтіння на OLED
    if PREV_GRAY is not None and PREV_GRAY.shape == gray.shape:
        gray = 0.72 * gray + 0.28 * PREV_GRAY
    PREV_GRAY = gray

    # Невеликий зсув порогу (0.03) робить силуети читабельнішими
    mono = (gray + 0.03) > BAYER_8X8_TILED
    return mono_to_ssd1306(mono)


def find_wad_path():
    env_wad = os.environ.get("DOOM_WAD")
    if env_wad and os.path.exists(env_wad):
        return env_wad
    for path in WAD_CANDIDATES:
        if os.path.exists(path):
            return path
    return None


def build_map_playlist(wad_path: str):
    forced = os.environ.get("DOOM_MAP", "").strip().upper()
    name = os.path.basename(wad_path).lower()
    base_list = DOOM2_MAPS if ("doom2" in name or "freedoom2" in name) else DOOM1_MAPS
    if forced:
        if forced in base_list:
            idx = base_list.index(forced)
            return base_list[idx:] + base_list[:idx]
        return [forced] + base_list
    return base_list


def init_game(wad_path: str | None, map_name: str | None):
    if not HAS_VIZDOOM:
        return None

    game = vzd.DoomGame()
    if wad_path:
        print(f"Loading WAD: {wad_path}, map={map_name}")
        game.set_doom_game_path(wad_path)
        if map_name:
            game.set_doom_map(map_name)
        game.set_doom_skill(3)
        try:
            game.set_episode_timeout(0)
        except Exception:
            pass
        game.set_available_buttons([
            vzd.Button.MOVE_FORWARD,
            vzd.Button.TURN_LEFT,
            vzd.Button.TURN_RIGHT,
            vzd.Button.ATTACK,
            vzd.Button.USE,
        ])
    else:
        print("WAD not found, falling back to basic.cfg")
        scenario = os.path.join(vzd.scenarios_path, "basic.cfg")
        if os.path.exists(scenario):
            game.load_config(scenario)
        game.set_available_buttons([
            vzd.Button.MOVE_FORWARD,
            vzd.Button.TURN_LEFT,
            vzd.Button.TURN_RIGHT,
            vzd.Button.ATTACK,
        ])

    game.set_screen_resolution(vzd.ScreenResolution.RES_160X120)
    game.set_screen_format(vzd.ScreenFormat.RGB24)
    game.set_window_visible(False)
    game.init()
    game.new_episode()
    return game


def decode_buttons(mask: int, use_wad: bool):
    fwd = bool(mask & (1 << 0))
    left = bool(mask & (1 << 1))
    right = bool(mask & (1 << 2))
    fire = bool(mask & (1 << 3))
    if use_wad:
        use = fwd and fire
        return [fwd, left, right, fire, use], left or right
    return [fwd, left, right, fire], left or right


async def broadcast(payload: bytes):
    if not CLIENTS:
        return
    dead = []
    for ws in list(CLIENTS):
        try:
            await ws.send(payload)
        except Exception:
            dead.append(ws)
    for ws in dead:
        CLIENTS.discard(ws)


async def game_loop():
    global LATEST_BUTTONS, PREV_GRAY
    wad_path = find_wad_path()
    playlist = build_map_playlist(wad_path) if wad_path else [None]
    map_idx = 0
    game = None
    tick = 0

    try:
        try:
            if HAS_VIZDOOM and wad_path:
                await broadcast(status_screen_to_ssd1306("LOADING WAD", playlist[0] or ""))
                game = init_game(wad_path, playlist[0])
            elif HAS_VIZDOOM:
                await broadcast(status_screen_to_ssd1306("NO WAD FOUND", "basic.cfg"))
                game = init_game(None, None)
            else:
                await broadcast(status_screen_to_ssd1306("NO VIZDOOM", "FALLBACK GFX"))
        except Exception as e:
            print(f"init_game failed: {e}")
            await broadcast(status_screen_to_ssd1306("WAD INIT ERR", "FALLBACK basic"))
            try:
                game = init_game(None, None)
            except Exception as e2:
                print(f"fallback init_game failed: {e2}")
                game = None

        while True:
            if game is not None:
                if game.is_episode_finished():
                    is_dead = False
                    try:
                        is_dead = bool(game.is_player_dead())
                    except Exception:
                        is_dead = False

                    if is_dead:
                        await broadcast(status_screen_to_ssd1306("YOU DIED", playlist[map_idx] or ""))
                        await asyncio.sleep(1.5)
                        PREV_GRAY = None
                        game.new_episode()
                    elif wad_path and len(playlist) > 1:
                        map_idx = (map_idx + 1) % len(playlist)
                        next_map = playlist[map_idx]
                        await broadcast(status_screen_to_ssd1306("NEXT LEVEL", next_map))
                        game.close()
                        PREV_GRAY = None
                        game = init_game(wad_path, next_map)
                    else:
                        PREV_GRAY = None
                        game.new_episode()

                actions, is_turning = decode_buttons(LATEST_BUTTONS, wad_path is not None)
                # Помірна швидкість повороту (зменшено з 3 до 2)
                tics = 2 if is_turning else 1
                game.make_action(actions, tics)
                state = game.get_state()
                rgb = state.screen_buffer if state else np.zeros((120, 160, 3), dtype=np.uint8)
                payload = frame_to_ssd1306(rgb)
            else:
                x = np.arange(160)[None, :]
                y = np.arange(120)[:, None]
                r = ((x + tick * 4) % 255).astype(np.uint8)
                g = ((y + tick * 2) % 255).astype(np.uint8)
                b = np.full((120, 160), 120, dtype=np.uint8)
                payload = frame_to_ssd1306(np.stack([r, g, b], axis=-1))

            await broadcast(payload)
            tick += 1
            await asyncio.sleep(0.05)  # ~20 FPS
    finally:
        if game is not None:
            game.close()


async def process_request(connection, request):
    if request.path == "/health":
        return connection.respond(200, "OK\n")
    return None


async def ws_handler(ws):
    global LATEST_BUTTONS
    CLIENTS.add(ws)
    try:
        async for msg in ws:
            if isinstance(msg, (bytes, bytearray)) and len(msg) >= 1:
                LATEST_BUTTONS = msg[0]
    except (websockets.exceptions.ConnectionClosed, EOFError):
        pass
    finally:
        CLIENTS.discard(ws)


async def main():
    port = int(os.environ.get("PORT", "8765"))
    asyncio.create_task(game_loop())
    async with websockets.serve(ws_handler, "0.0.0.0", port, process_request=process_request):
        print(f"Doom OLED server on :{port} (vizdoom={HAS_VIZDOOM})")
        await asyncio.Future()


if __name__ == "__main__":
    asyncio.run(main())
