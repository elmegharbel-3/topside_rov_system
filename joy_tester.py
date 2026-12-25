#!/usr/bin/env python3
"""Joystick detector and live analyzer (pygame 2). Press Ctrl+C to quit."""

import os
import sys

# Must be set before importing pygame
os.environ["PYGAME_HIDE_SUPPORT_PROMPT"] = "1"
os.environ["SDL_JOYSTICK_ALLOW_BACKGROUND_EVENTS"] = "1"  # read while unfocused
os.environ["SDL_VIDEODRIVER"] = "dummy"                   # no window needed

import pygame

# ---------------- settings ----------------
JOYSTICK_INDEX = 0   # <-- choose your joystick here (see the printed list)
REFRESH_HZ = 30
DEADZONE = 0.08      # used only for the "ACTIVE" marker
BAR_WIDTH = 31       # odd number, so there is a true center
# ------------------------------------------


def describe(js):
    return (f"{js.get_name()} | axes={js.get_numaxes()} buttons={js.get_numbuttons()} "
            f"hats={js.get_numhats()} balls={js.get_numballs()}\n"
            f"      GUID={js.get_guid()}  instance_id={js.get_instance_id()}")


def scan():
    count = pygame.joystick.get_count()
    print(f"Found {count} joystick(s):")
    for i in range(count):
        print(f"  [{i}] {describe(pygame.joystick.Joystick(i))}")
    return count


def bar(value):
    cells = ["-"] * BAR_WIDTH
    cells[BAR_WIDTH // 2] = "|"
    pos = round((max(-1.0, min(1.0, value)) + 1) / 2 * (BAR_WIDTH - 1))
    cells[pos] = "#"
    return "".join(cells)


class Stats:
    """Remembers what each input has done since connecting."""

    def __init__(self, js):
        axes = [js.get_axis(i) for i in range(js.get_numaxes())]
        self.low = axes[:]
        self.high = axes[:]
        self.presses = [0] * js.get_numbuttons()
        self.hats_seen = [set() for _ in range(js.get_numhats())]
        self.last_event = "none yet"

    def handle(self, e):
        if e.type == pygame.JOYAXISMOTION:
            if abs(e.value) > DEADZONE:
                self.last_event = f"axis {e.axis} -> {e.value:+.3f}"
        elif e.type == pygame.JOYBUTTONDOWN:
            self.presses[e.button] += 1
            self.last_event = f"button {e.button} DOWN"
        elif e.type == pygame.JOYBUTTONUP:
            self.last_event = f"button {e.button} UP"
        elif e.type == pygame.JOYHATMOTION:
            self.hats_seen[e.hat].add(e.value)
            self.last_event = f"hat {e.hat} -> {e.value}"
        elif e.type == pygame.JOYBALLMOTION:
            self.last_event = f"ball {e.ball} -> {e.rel}"


def screen(js, st):
    lines = [f"[{JOYSTICK_INDEX}] {describe(js)}",
             f"      power={js.get_power_level()}",
             "",
             "AXES       value                                     min     max"]

    for i in range(js.get_numaxes()):
        v = js.get_axis(i)
        st.low[i] = min(st.low[i], v)
        st.high[i] = max(st.high[i], v)
        mark = "ACTIVE" if abs(v) > DEADZONE else ""
        lines.append(f"  {i:>2}  {v:+.3f}  [{bar(v)}]  {st.low[i]:+.3f}  "
                     f"{st.high[i]:+.3f}  {mark}")

    lines += ["", "BUTTONS  (# = pressed, number after x = press count)"]
    cells = [f"{i:>2}:{'#' if js.get_button(i) else '.'} x{st.presses[i]:<4}"
             for i in range(js.get_numbuttons())]
    lines += ["  " + "  ".join(cells[i:i + 6]) for i in range(0, len(cells), 6)]

    lines += ["", "HATS"]
    for i in range(js.get_numhats()):
        lines.append(f"  {i}: {str(js.get_hat(i)):<9} directions seen: "
                     f"{len(st.hats_seen[i] - {(0, 0)})}/8")

    if js.get_numballs():
        lines += ["", "BALLS"]
        lines += [f"  {i}: {js.get_ball(i)}" for i in range(js.get_numballs())]

    lines += ["", f"Last event: {st.last_event}", "Ctrl+C to quit"]
    return lines


def main():
    pygame.init()
    pygame.joystick.init()
    pygame.event.pump()

    count = scan()
    if not 0 <= JOYSTICK_INDEX < count:
        print(f"\nJOYSTICK_INDEX={JOYSTICK_INDEX} is not available. "
              "Plug in a joystick or change the index.")
        pygame.quit()
        return

    js = pygame.joystick.Joystick(JOYSTICK_INDEX)
    st = Stats(js)
    input("\nPress Enter to start analyzing (don't touch the sticks yet)...")

    if os.name == "nt":
        os.system("")  # enables ANSI escape codes on Windows terminals
    out = sys.stdout
    out.write("\033[?1049h\033[?25l")  # alternate screen, hide cursor
    clock = pygame.time.Clock()
    reason = "Stopped."

    try:
        running = True
        while running:
            for e in pygame.event.get():
                if e.type == pygame.JOYDEVICEREMOVED and e.instance_id == js.get_instance_id():
                    reason = "Joystick disconnected."
                    running = False
                elif getattr(e, "instance_id", None) == js.get_instance_id():
                    st.handle(e)

            if running:
                # cursor home, overwrite each line, then clear leftovers
                out.write("\033[H" + "".join(l.replace("\n", "\033[K\n") + "\033[K\n"
                                             for l in screen(js, st)) + "\033[J")
                out.flush()
                clock.tick(REFRESH_HZ)
    except KeyboardInterrupt:
        pass
    finally:
        out.write("\033[?25h\033[?1049l")  # restore the terminal
        out.flush()

    print(reason)
    print("\nSummary")
    for i, (lo, hi) in enumerate(zip(st.low, st.high)):
        print(f"  axis {i}: min {lo:+.3f}  max {hi:+.3f}")
    used = [i for i, n in enumerate(st.presses) if n]
    print(f"  buttons pressed: {used or 'none'}")
    pygame.quit()


if __name__ == "__main__":
    main()