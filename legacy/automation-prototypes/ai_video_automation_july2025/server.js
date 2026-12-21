const { createServer } = require("http")
const { parse } = require("url")
const next = require("next")
const { wsManager } = require("./lib/websocket-manager")

const dev = process.env.NODE_ENV !== "production"
const hostname = "localhost"
const port = process.env.PORT || 3000

const app = next({ dev, hostname, port })
const handle = app.getRequestHandler()

app.prepare().then(() => {
  const server = createServer(async (req, res) => {
    try {
      const parsedUrl = parse(req.url, true)
      await handle(req, res, parsedUrl)
    } catch (err) {
      console.error("Error occurred handling", req.url, err)
      res.statusCode = 500
      res.end("internal server error")
    }
  })

  // Initialize WebSocket manager
  wsManager.initialize(server)

  server.listen(port, (err) => {
    if (err) throw err
    console.log(`> Ready on http://${hostname}:${port}`)
    console.log("> WebSocket server ready for real-time updates")
  })

  // Graceful shutdown
  process.on("SIGTERM", () => {
    console.log("SIGTERM received, shutting down gracefully")
    wsManager.shutdown()
    server.close(() => {
      console.log("Server closed")
      process.exit(0)
    })
  })

  process.on("SIGINT", () => {
    console.log("SIGINT received, shutting down gracefully")
    wsManager.shutdown()
    server.close(() => {
      console.log("Server closed")
      process.exit(0)
    })
  })
})
