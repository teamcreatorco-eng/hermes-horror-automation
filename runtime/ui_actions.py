"""Shared deterministic Playwright UI helpers with vision fallback ONLY on selector failure."""
import time

from studio.handoff import editor_text_matches
from runtime.vision_fallback import SelectorNotFoundError, recover_control_and_click


def find_first(page, candidates: list[str], *, timeout_ms: int = 15000, poll_ms: int = 200):
    """Return the first visible locator among ordered selector candidates, or raise."""
    deadline = time.monotonic() + (timeout_ms / 1000.0)
    while True:
        for selector in candidates:
            matches = page.locator(selector)
            try:
                count = matches.count()
            except Exception:
                count = 0
            for idx in range(count):
                loc = matches.nth(idx)
                try:
                    if loc.is_visible():
                        return loc
                except Exception:
                    continue
        if page.is_closed():
            raise RuntimeError("Automation browser closed.")
        if time.monotonic() >= deadline:
            break
        page.wait_for_timeout(poll_ms)
    raise SelectorNotFoundError(f"Control missing at {page.url}: {' | '.join(candidates)}")


def read_locator_text(locator) -> str:
    """Read value from input/textarea or inner_text from contenteditable/textbox."""
    try:
        tag = locator.evaluate("el => el.tagName")
    except Exception:
        tag = ""
    if str(tag).upper() in ("INPUT", "TEXTAREA", "SELECT"):
        return locator.input_value()
    return locator.inner_text()


def click_control(
    page,
    control_name: str,
    candidates: list[str],
    *,
    timeout_ms: int = 15000,
    double: bool = False,
    allow_vision: bool = True,
    vision_fn=None,
):
    """Click a deterministic selector; invoke vision fallback ONLY if all selectors break."""
    try:
        loc = find_first(page, candidates, timeout_ms=timeout_ms)
        if double:
            loc.dblclick(timeout=timeout_ms)
        else:
            loc.click(timeout=timeout_ms)
        return {"method": "selector", "control": control_name}
    except SelectorNotFoundError:
        if not allow_vision:
            raise
        kwargs = {"action": "dblclick" if double else "click"}
        if vision_fn is not None:
            kwargs["vision_fn"] = vision_fn
        return {"method": "vision", **recover_control_and_click(page, control_name, candidates, **kwargs)}


def fill_control(
    page,
    control_name: str,
    candidates: list[str],
    text: str,
    *,
    timeout_ms: int = 15000,
    verify: bool = True,
    allow_vision: bool = True,
    vision_fn=None,
) -> str:
    """Fill an input/contenteditable cleanly and verify readback."""
    try:
        loc = find_first(page, candidates, timeout_ms=timeout_ms)
        loc.click(timeout=timeout_ms)
        try:
            loc.fill(text, timeout=timeout_ms)
        except Exception:
            page.keyboard.press("ControlOrMeta+A")
            page.keyboard.press("Backspace")
            page.keyboard.insert_text(text)
        observed = read_locator_text(loc)
        if verify and not editor_text_matches(text, observed):
            # Retry once with keyboard select-all + insert_text for React/contenteditable fields.
            loc.click(timeout=timeout_ms)
            page.keyboard.press("ControlOrMeta+A")
            page.keyboard.press("Backspace")
            page.keyboard.insert_text(text)
            observed = read_locator_text(loc)
            if not editor_text_matches(text, observed):
                raise RuntimeError(f"{control_name} readback mismatch after fill.")
        return observed
    except SelectorNotFoundError:
        if not allow_vision:
            raise
        kwargs = {"action": "fill", "text": text}
        if vision_fn is not None:
            kwargs["vision_fn"] = vision_fn
        recover_control_and_click(page, control_name, candidates, **kwargs)
        return text
