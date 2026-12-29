import { type NextRequest, NextResponse } from "next/server"
import { generateToken } from "@/lib/auth"
import { cookies } from "next/headers"

export async function POST(request: NextRequest) {
  try {
    const { email, password } = await request.json()

    // In production, validate credentials against database
    // For demo purposes, we'll use simple validation
    if (email === "admin@example.com" && password === "admin123") {
      const token = generateToken({
        userId: "admin-1",
        email: "admin@example.com",
        role: "admin",
      })

      const cookieStore = await cookies()
      cookieStore.set("auth-token", token, {
        httpOnly: true,
        secure: process.env.NODE_ENV === "production",
        sameSite: "strict",
        maxAge: 24 * 60 * 60, // 24 hours
      })

      return NextResponse.json({
        success: true,
        user: {
          userId: "admin-1",
          email: "admin@example.com",
          role: "admin",
        },
        token, // Also return token for WebSocket authentication
      })
    } else if (email && password) {
      // Regular user login
      const userId = `user-${Date.now()}`
      const token = generateToken({
        userId,
        email,
        role: "user",
        projectAccess: [], // Will be populated based on user's projects
      })

      const cookieStore = await cookies()
      cookieStore.set("auth-token", token, {
        httpOnly: true,
        secure: process.env.NODE_ENV === "production",
        sameSite: "strict",
        maxAge: 24 * 60 * 60,
      })

      return NextResponse.json({
        success: true,
        user: {
          userId,
          email,
          role: "user",
        },
        token,
      })
    }

    return NextResponse.json({ error: "Invalid credentials" }, { status: 401 })
  } catch (error) {
    console.error("Login error:", error)
    return NextResponse.json({ error: "Login failed" }, { status: 500 })
  }
}
