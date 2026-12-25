# sister-cams

Place list and webcam stills for an ESP32 desk display. Same layout as `weather-cams`: `config/cams.json` on `main` lists the places, and a GitHub Actions job turns each camera into a baseline JPEG on the `cams` branch (`<id>.jpg` plus `status.json`).

## Turning it on
The device reads `raw.githubusercontent.com`, so the repo must be **public**. While it is private the job runs only every 3 hours, to save Actions minutes; once public it runs about every 5 minutes without any other change.

## Editing cameras
Groups: `fam`, `fav`, `ski`, `other`. Limits in the firmware: 24 places per group, 40 in total, file under 40,000 bytes, ASCII names. The nearest place whose `radius` (degrees) covers the location wins, so keep small radii for neighbours such as Vatican/Rome and Murano/Venice.

`sources` are tried in order; the first that works wins:
- `still`: direct picture address (jpg, png, webp)
- `hls`: video address ffmpeg can read
- `page`: a web page opened in a headless browser (`wait` seconds, optional `selector`)
- `txdot`: Texas DOT traffic camera (`district`, `camera`)
- `youtube`: YouTube blocks GitHub's servers, so this rarely works

A place with an empty `sources` list has no picture yet.

## Choosing cameras
- `i.ytimg.com/.../maxresdefault_live.jpg` is only a live frame on some channels. Many return a fixed poster, so compare two fetches before trusting one.
- SkylineWebcams' terms forbid automated copying, so it is not used here.

## Testing locally
    pip install -r tools/requirements.txt
    python tools/mirror_cams.py config/cams.json out
