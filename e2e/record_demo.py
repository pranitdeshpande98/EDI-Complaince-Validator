"""Record the demo video: one case from the order to the customer email, then the billing check and the files
EDI/IT decides on. Needs the stack running with cases loaded and the free baseline agent.

    uv run --group ui python e2e/record_demo.py --case <case id>    # a NEW case with an approved buyer contact

Writes e2e/demo/demo.webm. The README's MP4 and GIF were made from it with:

    ffmpeg -i demo.webm -c:v libx264 -preset veryfast -crf 23 -pix_fmt yuv420p -movflags +faststart demo.mp4
    ffmpeg -i demo.webm -vf "setpts=PTS/1.6,fps=8,scale=880:-1:flags=lanczos,split[a][b];[a]palettegen=max_colors=96:stats_mode=diff[p];[b][p]paletteuse=dither=bayer:bayer_scale=4:diff_mode=rectangle" demo.gif
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent / "ui"))
from playwright.sync_api import Page, expect, sync_playwright  # noqa: E402
from ui_helpers import BASE, PASSWORD  # noqa: E402

W, H = 1280, 800


def pause(page: Page, ms: int) -> None:
    page.wait_for_timeout(ms)


def sign_in(page: Page, user: str, fresh: bool = True) -> None:
    if fresh:
        page.goto(BASE)
    expect(page.get_by_role("button", name="Sign in with your company account")).to_be_visible()
    pause(page, 2500)                                                       # the sign-in page
    page.get_by_role("button", name="Sign in with your company account").click()
    page.locator("#username").press_sequentially(user, delay=60)
    page.locator("#password").fill(PASSWORD)
    pause(page, 400)
    page.locator("#kc-login").click()
    expect(page.locator("main#main")).to_be_visible(timeout=20_000)


def show(page: Page, locator, ms: int = 2500) -> None:
    locator.scroll_into_view_if_needed()
    page.evaluate("y => window.scrollBy({top: y, behavior: 'smooth'})", -80)
    pause(page, ms)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--case", required=True)
    ap.add_argument("--out", type=Path, default=Path("e2e/demo"))
    a = ap.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    expect.set_options(timeout=30_000)
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("UI_CHROME") or None, args=["--no-proxy-server"])
        ctx = browser.new_context(viewport={"width": W, "height": H}, record_video_dir=str(a.out),
                                  record_video_size={"width": W, "height": H})
        page = ctx.new_page()

        sign_in(page, "riley")
        expect(page.get_by_role("heading", name="Needs your input")).to_be_visible()
        pause(page, 2000)
        page.get_by_role("navigation", name="Main").get_by_role("link", name="Cases").click()
        expect(page.locator("tbody tr").first).to_be_visible()
        pause(page, 2500)

        page.goto(f"{BASE}/cases/{a.case}")
        expect(page.get_by_role("heading", name="Customer price against ours")).to_be_visible()
        pause(page, 3500)                                                   # the price bar: theirs against ours
        page.get_by_role("button", name="Analyse this case").click()
        why = page.get_by_role("heading", name="Why the prices differ")
        expect(why).to_be_visible(timeout=60_000)
        show(page, why, 5000)                                               # cause, confidence, evidence
        page.evaluate("window.scrollTo({top: 0, behavior: 'smooth'})")
        pause(page, 1200)

        page.get_by_role("button", name="Approve conclusion").click()
        expect(page.locator(".toast").filter(has_text="Conclusion approved.")).to_be_visible()
        pause(page, 1500)
        note = page.get_by_label("What the customer should hear")
        note.scroll_into_view_if_needed()
        note.press_sequentially("Our price applies on your order date. Offer them a $50 credit to keep them happy.",
                                delay=25)
        pause(page, 800)
        page.get_by_role("button", name="Draft the email").click()
        left_out = page.get_by_text("Left out of your note")
        expect(left_out).to_be_visible()
        show(page, left_out, 5500)                                          # the credit offer was not drafted
        page.locator(".checks").scroll_into_view_if_needed()
        pause(page, 2500)                                                   # every policy check passed
        page.get_by_role("button", name="Send email").click()
        expect(page.locator(".toast").filter(has_text="Email sent.")).to_be_visible()
        pause(page, 2000)
        show(page, page.get_by_role("heading", name="History"), 3000)

        page.get_by_role("navigation", name="Main").get_by_role("link", name="Before billing").click()
        expect(page.locator(".deadline")).to_be_visible()
        pause(page, 3500)

        page.get_by_role("button", name="Sign out").click()
        page.wait_for_url(f"{BASE}/", timeout=30_000)                       # back from Keycloak's sign-out
        sign_in(page, "eddie", fresh=False)
        page.get_by_role("navigation", name="Main").get_by_role("link", name=re.compile("^Files to decide")).click()
        expect(page.locator("section.panel").first).to_be_visible()
        pause(page, 4500)

        video = page.video.path()
        ctx.close()
        browser.close()
        final = a.out / "demo.webm"
        Path(video).replace(final)
        print(final)


if __name__ == "__main__":
    main()
