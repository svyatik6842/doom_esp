import asyncio
import os
import numpy as np
from PIL import Image
import websockets

try:
    import vizdoom as vzd
    HAS_VIZDOOM = True
except Exception:
    HAS_VIZDOOM = False

BAYER_4X4 = (np.array([
    [ 0,  8,  2, 10],
    [12,  4, 14,  6],
    [ 3, 11,  1,  9],
    [15,  7, 13,  5]
], dtype=np.float32) + 0.5) / 16.0

LATEST_BUTTONS = 0
CLIENTS = set()


def frame_to_ssd1306(rgb: np.ndarray) -> bytes:
    img = Image.fromarray(rgb, mode="RGB").convert("L").resize((128, 64))
    gray = np.asarray(img, dtype=np.float32) / 255.0
    tiled = np.tile(BAYER_4X4, (64 // 4, 128 // 4))
    mono = (gray > tiled).astype(np.uint8)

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


def init_game():
    if not HAS_VIZDOOM:
        return None
    game = vzd.DoomGame()
    scenario = os.path.join(vzd.scenarios_path, "basic.cfg")
    if os.path.exists(scenario):
        game.load_config(scenario)
    game.set_screen_resolution(vzd.ScreenResolution.RES_160X120)
    game.set_screen_format(vzd.ScreenFormat.RGB24)
    game.set_window_visible(False)
    game.set_available_buttons([
        vzd.Button.MOVE_FORWARD,
        vzd.Button.TURN_LEFT,
        vzd.Button.TURN_RIGHT,
        vzd.Button.ATTACK,
    ])
    game.init()
    game.new_episode()
    return game


def decode_buttons(mask: int):
    return [
        bool(mask & (1 << 0)),  # Вперёд
        bool(mask & (1 << 1)),  # Влево
        bool(mask & (1 << 2)),  # Вправо
        bool(mask & (1 << 3)),  # Огонь
    ]


async def game_loop():
    global LATEST_BUTTONS
    game = init_game()
    tick = 0
    try:
        while True:
            if game is not None:
                if game.is_episode_finished():
                    game.new_episode()
                game.make_action(decode_buttons(LATEST_BUTTONS), 1)
                state = game.get_state()
                rgb = state.screen_buffer if state else np.zeros((120, 160, 3), dtype=np.uint8)
            else:
                # Запасной кадр, если ViZDoom не собрался на бесплатном инстансе
                x = np.arange(160)[None, :]
                y = np.arange(120)[:, None]
                r = ((x + tick * 4) % 255).astype(np.uint8)
                g = ((y + tick * 2) % 255).astype(np.uint8)
                b = np.full((120, 160), 120, dtype=np.uint8)
                rgb = np.stack([r, g, b], axis=-1)

            payload = frame_to_ssd1306(rgb)
            if CLIENTS:
                dead = []
                for ws in list(CLIENTS):
                    try:
                        await ws.send(payload)
                    except Exception:
                        dead.append(ws)
                for ws in dead:
                    CLIENTS.discard(ws)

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
