import { type NextRequest, NextResponse } from "next/server"
import { writeFile } from "fs/promises"
import path from "path"
import { v4 as uuidv4 } from "uuid"

export async function POST(request: NextRequest) {
  try {
    const formData = await request.formData()
    const file = formData.get("file") as File
    const assetType = formData.get("type") as string // 'background', 'music', 'voice'

    if (!file) {
      return NextResponse.json({ error: "No file provided" }, { status: 400 })
    }

    // Validate file type
    const allowedTypes = {
      background: ["image/jpeg", "image/png", "image/webp", "video/mp4"],
      music: ["audio/mpeg", "audio/wav", "audio/ogg"],
      voice: ["audio/mpeg", "audio/wav", "audio/ogg"],
    }

    if (!allowedTypes[assetType as keyof typeof allowedTypes]?.includes(file.type)) {
      return NextResponse.json({ error: "Invalid file type for asset category" }, { status: 400 })
    }

    // Generate unique filename
    const fileExtension = path.extname(file.name)
    const fileName = `${uuidv4()}${fileExtension}`
    const uploadDir = path.join(process.cwd(), "public", "assets", assetType)
    const filePath = path.join(uploadDir, fileName)

    // Convert file to buffer and save
    const bytes = await file.arrayBuffer()
    const buffer = Buffer.from(bytes)

    await writeFile(filePath, buffer)

    const publicUrl = `/assets/${assetType}/${fileName}`

    return NextResponse.json({
      success: true,
      fileName,
      publicUrl,
      fileSize: file.size,
      fileType: file.type,
      uploadedAt: new Date().toISOString(),
    })
  } catch (error) {
    console.error("Asset upload error:", error)
    return NextResponse.json({ error: "Failed to upload asset" }, { status: 500 })
  }
}
