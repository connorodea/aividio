import { type NextRequest, NextResponse } from "next/server"

export async function GET(request: NextRequest, { params }: { params: { voiceId: string } }) {
  try {
    const { voiceId } = params

    // In production, this would generate or fetch actual voice preview
    // For now, we'll return a mock audio URL
    const mockPreviewUrl = `/audio/previews/${voiceId}_preview.mp3`

    return NextResponse.json({
      success: true,
      previewUrl: mockPreviewUrl,
      duration: 3, // 3 seconds preview
      sampleText:
        "Hello, this is a preview of my voice. I can help bring your scripts to life with natural, engaging speech.",
    })
  } catch (error) {
    console.error("Voice preview error:", error)
    return NextResponse.json({ error: "Failed to generate voice preview" }, { status: 500 })
  }
}
