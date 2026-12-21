"use client"

import { useEffect, useRef, useState, useCallback } from "react"

export interface WebSocketMessage {
  type: "progress" | "status" | "error" | "complete" | "auth_required" | "auth_success" | "auth_failed"
  projectId: string
  data: any
  timestamp?: number
}

export interface UseWebSocketOptions {
  projectId: string
  authToken?: string
  onMessage?: (message: WebSocketMessage) => void
  onProgress?: (progress: any) => void
  onComplete?: (data: any) => void
  onError?: (error: string) => void
  onAuthRequired?: () => void
  onAuthSuccess?: (data: any) => void
  onAuthFailed?: (error: string) => void
  reconnectAttempts?: number
  reconnectInterval?: number
}

export function useWebSocket({
  projectId,
  authToken,
  onMessage,
  onProgress,
  onComplete,
  onError,
  onAuthRequired,
  onAuthSuccess,
  onAuthFailed,
  reconnectAttempts = 5,
  reconnectInterval = 3000,
}: UseWebSocketOptions) {
  const [isConnected, setIsConnected] = useState(false)
  const [isAuthenticated, setIsAuthenticated] = useState(false)
  const [connectionStatus, setConnectionStatus] = useState<
    "connecting" | "connected" | "authenticated" | "disconnected" | "error" | "auth_required"
  >("disconnected")
  const [lastMessage, setLastMessage] = useState<WebSocketMessage | null>(null)

  const wsRef = useRef<WebSocket | null>(null)
  const reconnectTimeoutRef = useRef<NodeJS.Timeout | null>(null)
  const reconnectCountRef = useRef(0)
  const mountedRef = useRef(true)

  const connect = useCallback(() => {
    if (!mountedRef.current || wsRef.current?.readyState === WebSocket.OPEN) {
      return
    }

    if (!authToken) {
      setConnectionStatus("auth_required")
      onAuthRequired?.()
      return
    }

    setConnectionStatus("connecting")

    try {
      const protocol = window.location.protocol === "https:" ? "wss:" : "ws:"
      const wsUrl = `${protocol}//${window.location.host}/api/ws?projectId=${projectId}&token=${authToken}`

      console.log(`Connecting to authenticated WebSocket: ${wsUrl}`)

      const ws = new WebSocket(wsUrl)
      wsRef.current = ws

      ws.onopen = () => {
        console.log("WebSocket connected")
        setIsConnected(true)
        setConnectionStatus("connected")
        reconnectCountRef.current = 0
      }

      ws.onmessage = (event) => {
        try {
          const message: WebSocketMessage = JSON.parse(event.data)
          console.log("WebSocket message received:", message)

          setLastMessage(message)
          onMessage?.(message)

          // Handle specific message types
          switch (message.type) {
            case "auth_success":
              setIsAuthenticated(true)
              setConnectionStatus("authenticated")
              onAuthSuccess?.(message.data)
              break
            case "auth_failed":
              setIsAuthenticated(false)
              setConnectionStatus("auth_required")
              onAuthFailed?.(message.data.error || "Authentication failed")
              break
            case "auth_required":
              setIsAuthenticated(false)
              setConnectionStatus("auth_required")
              onAuthRequired?.()
              break
            case "progress":
              onProgress?.(message.data)
              break
            case "complete":
              onComplete?.(message.data)
              break
            case "error":
              onError?.(message.data.error || message.data.message)
              break
          }
        } catch (error) {
          console.error("Error parsing WebSocket message:", error)
        }
      }

      ws.onclose = (event) => {
        console.log("WebSocket disconnected:", event.code, event.reason)
        setIsConnected(false)
        setIsAuthenticated(false)
        setConnectionStatus("disconnected")
        wsRef.current = null

        // Handle specific close codes
        if (event.code === 1008) {
          // Authentication related closure
          setConnectionStatus("auth_required")
          onAuthRequired?.()
          return
        }

        // Attempt to reconnect if not intentionally closed
        if (mountedRef.current && event.code !== 1000 && reconnectCountRef.current < reconnectAttempts) {
          reconnectCountRef.current++
          console.log(`Attempting to reconnect (${reconnectCountRef.current}/${reconnectAttempts})...`)

          reconnectTimeoutRef.current = setTimeout(() => {
            connect()
          }, reconnectInterval)
        }
      }

      ws.onerror = (error) => {
        console.error("WebSocket error:", error)
        setConnectionStatus("error")
      }
    } catch (error) {
      console.error("Failed to create WebSocket connection:", error)
      setConnectionStatus("error")
    }
  }, [
    projectId,
    authToken,
    onMessage,
    onProgress,
    onComplete,
    onError,
    onAuthRequired,
    onAuthSuccess,
    onAuthFailed,
    reconnectAttempts,
    reconnectInterval,
  ])

  const disconnect = useCallback(() => {
    if (reconnectTimeoutRef.current) {
      clearTimeout(reconnectTimeoutRef.current)
      reconnectTimeoutRef.current = null
    }

    if (wsRef.current) {
      wsRef.current.close(1000, "Client disconnect")
      wsRef.current = null
    }

    setIsConnected(false)
    setIsAuthenticated(false)
    setConnectionStatus("disconnected")
  }, [])

  const sendMessage = useCallback(
    (message: any) => {
      if (wsRef.current?.readyState === WebSocket.OPEN && isAuthenticated) {
        wsRef.current.send(JSON.stringify(message))
        return true
      }
      return false
    },
    [isAuthenticated],
  )

  // Connect on mount and when dependencies change
  useEffect(() => {
    mountedRef.current = true
    connect()

    return () => {
      mountedRef.current = false
      disconnect()
    }
  }, [connect, disconnect])

  // Cleanup on unmount
  useEffect(() => {
    return () => {
      mountedRef.current = false
      if (reconnectTimeoutRef.current) {
        clearTimeout(reconnectTimeoutRef.current)
      }
    }
  }, [])

  return {
    isConnected,
    isAuthenticated,
    connectionStatus,
    lastMessage,
    connect,
    disconnect,
    sendMessage,
  }
}
