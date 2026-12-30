import jwt from "jsonwebtoken"
import { cookies } from "next/headers"

const JWT_SECRET = process.env.JWT_SECRET || "your-secret-key"

export interface UserPayload {
  userId: string
  email: string
  role: "user" | "admin"
  projectAccess?: string[]
}

export function generateToken(payload: UserPayload): string {
  return jwt.sign(payload, JWT_SECRET, { expiresIn: "24h" })
}

export function verifyToken(token: string): UserPayload | null {
  try {
    return jwt.verify(token, JWT_SECRET) as UserPayload
  } catch (error) {
    console.error("Token verification failed:", error)
    return null
  }
}

export async function getCurrentUser(): Promise<UserPayload | null> {
  try {
    const cookieStore = await cookies()
    const token = cookieStore.get("auth-token")?.value

    if (!token) {
      return null
    }

    return verifyToken(token)
  } catch (error) {
    console.error("Failed to get current user:", error)
    return null
  }
}

export function hasProjectAccess(user: UserPayload, projectId: string): boolean {
  // Admin has access to all projects
  if (user.role === "admin") {
    return true
  }

  // Check if user has specific project access
  return user.projectAccess?.includes(projectId) || false
}
