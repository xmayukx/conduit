# Illustration sources

`make_illustrations.py` writes the SVG files in `svg/`. The PNGs in `docs/images/` are those SVGs rendered at 2x
(800 units wide, so 1600 px). To redraw one, edit the script, run `python3 make_illustrations.py`, then render
the SVG to PNG, for example with headless Chrome and `--force-device-scale-factor=2`.
