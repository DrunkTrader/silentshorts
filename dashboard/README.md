# Dashboard

React + Vite front end for the FastAPI backend. One page: paste a link or drop a
video, then edit, caption and download the clips, or send them to the publish queue.

```bash
npm ci
VITE_PROXY_TARGET=http://localhost:8000 npm run dev   # http://localhost:5173
```

| Command | Does |
| --- | --- |
| `npm run dev` | Dev server. Proxies `/api`, `/videos`, `/thumbnails` and `/render`. |
| `npm run build` | Static build in `dist/` (`Dockerfile`, stage `prod`, serves it with nginx). |
| `npm run lint` | ESLint, zero warnings allowed. |
| `npm test` | Node tests for the pure helpers in `src/lib`. |

| Variable | Default | Use |
| --- | --- | --- |
| `VITE_PROXY_TARGET` | `http://backend:8000` | Backend the dev server proxies to. |
| `VITE_RENDER_TARGET` | `http://renderer:3100` | Render service the dev server proxies to. |
| `VITE_API_URL` | empty (same origin) | Backend URL baked into a build. |

`src/App.jsx` is the shell and the job flow, `src/components/` the editors and modals,
`src/lib/` the pure logic, `src/remotion/` the in-browser preview and render. API keys
stay in the browser's localStorage and travel as request headers.
