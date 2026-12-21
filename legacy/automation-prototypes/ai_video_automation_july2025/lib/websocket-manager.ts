import { WebSocketServer, WebSocket } from "ws"
import type { IncomingMessage } from "http"
import { parse } from "url"
import { verifyToken, hasProjectAccess, type UserPayload } from "./auth"

export interface WebSocketMessage {
  type: "progress" | "status" | "error" | "complete" | "auth_required" | "auth_success" | "auth_failed"
  projectId: string
  data: any
  timestamp?: number
}

export interface VideoProgress {
  stage: "preparing" | "generating_audio" | "creating_visuals" | "compositing" | "finalizing" | "complete" | "error"
  progress: number
  message: string
  estimatedTimeRemaining?: number
  outputUrl?: string
  error?: string
}

interface AuthenticatedClient {
  ws: WebSocket
  user: UserPayload
  projectId: string
  connectedAt: Date
  lastActivity: Date
}

class WebSocketManager {
  private wss: WebSocketServer | null = null
  private clients: Map<string, Set<AuthenticatedClient>> = new Map()
  private heartbeatInterval: NodeJS.Timeout | null = null
  private cleanupInterval: NodeJS.Timeout | null = null
  private connectionStats = {
    totalConnections: 0,
    activeConnections: 0,
    authenticatedConnections: 0,
  }

  initialize(server: any) {
    this.wss = new WebSocketServer({
      server,
      path: "/api/ws",
      verifyClient: (info) => {
        // Basic verification - detailed auth happens after connection
        return true
      },
    })

    this.wss.on("connection", (ws: WebSocket, request: IncomingMessage) => {
      this.connectionStats.totalConnections++
      this.connectionStats.activeConnections++

      console.log(`New WebSocket connection. Total: ${this.connectionStats.activeConnections}`)

      // Parse project ID from query parameters
      const { query } = parse(request.url || "", true)
      const projectId = query.projectId as string
      const token = query.token as string

      if (!projectId) {
        this.sendToClient(ws, {
          type: "error",
          projectId: "",
          data: { error: "Project ID is required" },
        })
        ws.close(1008, "Project ID required")
        return
      }

      // Handle authentication
      this.authenticateConnection(ws, token, projectId, request)

      // Handle incoming messages
      ws.on("message", (data: Buffer) => {
        try {
          const message = JSON.parse(data.toString())
          this.handleClientMessage(ws, message, projectId)
        } catch (error) {
          console.error("Invalid WebSocket message:", error)
        }
      })

      // Handle client disconnect
      ws.on("close", (code, reason) => {
        console.log(`WebSocket connection closed: ${code} ${reason}`)
        this.connectionStats.activeConnections--
        this.removeClient(projectId, ws)
      })

      // Handle errors
      ws.on("error", (error) => {
        console.error("WebSocket error:", error)
        this.connectionStats.activeConnections--
        this.removeClient(projectId, ws)
      })

      // Send ping to keep connection alive
      ws.ping()
    })

    // Set up heartbeat to keep connections alive
    this.heartbeatInterval = setInterval(() => {
      this.wss?.clients.forEach((ws) => {
        if (ws.readyState === WebSocket.OPEN) {
          ws.ping()
        }
      })
    }, 30000) // Ping every 30 seconds

    // Set up cleanup for inactive connections
    this.cleanupInterval = setInterval(() => {
      this.cleanupInactiveConnections()
    }, 60000) // Cleanup every minute

    console.log("WebSocket server initialized with authentication")
  }

  private async authenticateConnection(ws: WebSocket, token: string, projectId: string, request: IncomingMessage) {
    try {
      if (!token) {
        this.sendToClient(ws, {
          type: "auth_required",
          projectId,
          data: { message: "Authentication token required" },
        })
        return
      }

      const user = verifyToken(token)
      if (!user) {
        this.sendToClient(ws, {
          type: "auth_failed",
          projectId,
          data: { error: "Invalid or expired token" },
        })
        ws.close(1008, "Authentication failed")
        return
      }

      // Check project access
      if (!hasProjectAccess(user, projectId)) {
        this.sendToClient(ws, {
          type: "auth_failed",
          projectId,
          data: { error: "Access denied to this project" },
        })
        ws.close(1008, "Access denied")
        return
      }

      // Create authenticated client
      const client: AuthenticatedClient = {
        ws,
        user,
        projectId,
        connectedAt: new Date(),
        lastActivity: new Date(),
      }

      this.addAuthenticatedClient(projectId, client)
      this.connectionStats.authenticatedConnections++

      // Send authentication success
      this.sendToClient(ws, {
        type: "auth_success",
        projectId,
        data: {
          message: "Connected to video generation updates",
          user: { userId: user.userId, email: user.email, role: user.role },
        },
      })

      console.log(`User ${user.email} authenticated for project ${projectId}`)
    } catch (error) {
      console.error("Authentication error:", error)
      this.sendToClient(ws, {
        type: "auth_failed",
        projectId,
        data: { error: "Authentication failed" },
      })
      ws.close(1011, "Authentication error")
    }
  }

  private addAuthenticatedClient(projectId: string, client: AuthenticatedClient) {
    if (!this.clients.has(projectId)) {
      this.clients.set(projectId, new Set())
    }
    this.clients.get(projectId)!.add(client)
    console.log(
      `Authenticated client added to project ${projectId}. Total clients: ${this.clients.get(projectId)!.size}`,
    )
  }

  private removeClient(projectId: string, ws: WebSocket) {
    const projectClients = this.clients.get(projectId)
    if (projectClients) {
      // Find and remove the client
      for (const client of projectClients) {
        if (client.ws === ws) {
          projectClients.delete(client)
          this.connectionStats.authenticatedConnections--
          break
        }
      }

      if (projectClients.size === 0) {
        this.clients.delete(projectId)
      }
      console.log(`Client removed from project ${projectId}. Remaining clients: ${projectClients.size}`)
    }
  }

  private handleClientMessage(ws: WebSocket, message: any, projectId: string) {
    // Find the authenticated client
    const projectClients = this.clients.get(projectId)
    let authenticatedClient: AuthenticatedClient | null = null

    if (projectClients) {
      for (const client of projectClients) {
        if (client.ws === ws) {
          authenticatedClient = client
          client.lastActivity = new Date()
          break
        }
      }
    }

    if (!authenticatedClient) {
      this.sendToClient(ws, {
        type: "auth_required",
        projectId,
        data: { error: "Client not authenticated" },
      })
      return
    }

    switch (message.type) {
      case "ping":
        this.sendToClient(ws, {
          type: "status",
          projectId,
          data: { message: "pong" },
        })
        break
      case "subscribe":
        // Client wants to subscribe to a different project
        if (message.projectId && hasProjectAccess(authenticatedClient.user, message.projectId)) {
          this.removeClient(projectId, ws)
          authenticatedClient.projectId = message.projectId
          this.addAuthenticatedClient(message.projectId, authenticatedClient)
        }
        break
      case "get_stats":
        if (authenticatedClient.user.role === "admin") {
          this.sendToClient(ws, {
            type: "status",
            projectId,
            data: {
              stats: this.connectionStats,
              activeProjects: this.getAllProjects(),
            },
          })
        }
        break
      default:
        console.log("Unknown message type:", message.type)
    }
  }

  private cleanupInactiveConnections() {
    const now = new Date()
    const inactiveThreshold = 5 * 60 * 1000 // 5 minutes

    for (const [projectId, clients] of this.clients.entries()) {
      const clientsToRemove: AuthenticatedClient[] = []

      for (const client of clients) {
        if (now.getTime() - client.lastActivity.getTime() > inactiveThreshold) {
          clientsToRemove.push(client)
        }
      }

      clientsToRemove.forEach((client) => {
        console.log(`Removing inactive client for project ${projectId}`)
        client.ws.close(1000, "Inactive connection")
        clients.delete(client)
        this.connectionStats.authenticatedConnections--
      })

      if (clients.size === 0) {
        this.clients.delete(projectId)
      }
    }
  }

  private sendToClient(ws: WebSocket, message: WebSocketMessage) {
    if (ws.readyState === WebSocket.OPEN) {
      try {
        message.timestamp = Date.now()
        ws.send(JSON.stringify(message))
      } catch (error) {
        console.error("Error sending WebSocket message:", error)
      }
    }
  }

  // Public methods for broadcasting updates
  broadcastProgress(projectId: string, progress: VideoProgress) {
    const clients = this.clients.get(projectId)
    if (clients) {
      const message: WebSocketMessage = {
        type: "progress",
        projectId,
        data: progress,
        timestamp: Date.now(),
      }

      clients.forEach((client) => {
        this.sendToClient(client.ws, message)
      })

      console.log(`Progress broadcast to ${clients.size} authenticated clients for project ${projectId}`)
    }
  }

  broadcastComplete(projectId: string, outputUrl: string) {
    const clients = this.clients.get(projectId)
    if (clients) {
      const message: WebSocketMessage = {
        type: "complete",
        projectId,
        data: { outputUrl, message: "Video generation completed successfully!" },
        timestamp: Date.now(),
      }

      clients.forEach((client) => {
        this.sendToClient(client.ws, message)
      })

      console.log(`Completion broadcast to ${clients.size} authenticated clients for project ${projectId}`)
    }
  }

  broadcastError(projectId: string, error: string) {
    const clients = this.clients.get(projectId)
    if (clients) {
      const message: WebSocketMessage = {
        type: "error",
        projectId,
        data: { error, message: "Video generation failed" },
        timestamp: Date.now(),
      }

      clients.forEach((client) => {
        this.sendToClient(client.ws, message)
      })

      console.log(`Error broadcast to ${clients.size} authenticated clients for project ${projectId}`)
    }
  }

  getClientCount(projectId: string): number {
    return this.clients.get(projectId)?.size || 0
  }

  getAllProjects(): string[] {
    return Array.from(this.clients.keys())
  }

  getConnectionStats() {
    return {
      ...this.connectionStats,
      activeProjects: this.getAllProjects().length,
      clientsPerProject: Object.fromEntries(
        Array.from(this.clients.entries()).map(([projectId, clients]) => [projectId, clients.size]),
      ),
    }
  }

  shutdown() {
    if (this.heartbeatInterval) {
      clearInterval(this.heartbeatInterval)
    }

    if (this.cleanupInterval) {
      clearInterval(this.cleanupInterval)
    }

    if (this.wss) {
      this.wss.clients.forEach((ws) => {
        ws.terminate()
      })
      this.wss.close()
    }

    this.clients.clear()
    console.log("WebSocket manager shut down")
  }
}

// Singleton instance
export const wsManager = new WebSocketManager()
