# Third-party notices

Video Studio includes code adapted from the projects below. Each adapted file names its source in a header
comment. Runtime dependencies and their licenses are listed in [docs/P0_LICENSE_AUDIT.md](docs/P0_LICENSE_AUDIT.md).

## Anthropic Python SDK (dependency, no code included)

- Source: https://github.com/anthropics/anthropic-sdk-python, MIT License. Used by `video_studio.agent`, which is off by
  default. `scripts/license_check.py` covers it and everything it pulls in.

## MCP Python SDK (optional dependency, no code included)

- Source: https://github.com/modelcontextprotocol/python-sdk, MIT License. Installed only by the `mcp` extra for
  `video-studio-mcp`; not in the Docker images. Audited 2026-10-31 at 1.30.0: its dependencies are MIT, BSD-3-Clause,
  Apache-2.0 or PSF-2.0 (`scripts/license_check.py` passes).

## Strawberry GraphQL (dependency, no code included)

- Source: https://github.com/strawberry-graphql/strawberry, MIT License, Copyright (c) 2018 Patrick Arminio.
  Used by `video_studio.gql` for the `/v1/graphql` endpoint (`strawberry-graphql[fastapi]`). Its SDL export is
  `docs/graphql/schema.graphql`. `scripts/license_check.py` covers it and everything it pulls in.

## Voicebox (integrated over HTTP, no code included)

- Source: https://github.com/jamiepine/voicebox (fork https://github.com/connorodea/voicebox) at commit
  `8af7efe62fab8d33e2a5dfbedabaa45f68a5184f`, MIT License, Copyright (c) 2026 Voicebox Contributors.
- Video Studio calls a Voicebox server that each tenant runs themselves, through its REST API
  (`src/video_studio/providers/voicebox.py`). No Voicebox code, models or assets are copied or distributed.
  Details: [docs/VOICEBOX.md](docs/VOICEBOX.md)

## MoneyPrinterTurbo

- Source: https://github.com/harry0703/MoneyPrinterTurbo at commit `6992380c5e82f07f3e1fc46b90927b6f1c655407`
- Adapted into: `src/video_studio/script_text.py` (from `app/utils/utils.py`, `app/models/const.py`),
  `src/video_studio/providers/pixabay.py` (from `app/services/material.py`)
- No assets (music, fonts, images) were taken. Details: [docs/integrations/MONEYPRINTERTURBO.md](docs/integrations/MONEYPRINTERTURBO.md)

```
MIT License

Copyright (c) 2024 Harry

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## shadcn/ui

- Source: https://github.com/shadcn-ui/ui; adapted Card component in `web/app/components/SettingsCard.tsx`.

```
MIT License

Copyright (c) 2023 shadcn

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.

```
