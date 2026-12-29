import { generateText } from "ai"
import { openai } from "@ai-sdk/openai"
import { type NextRequest, NextResponse } from "next/server"

export async function POST(request: NextRequest) {
  try {
    const { topic, tone, duration, audience, style } = await request.json()

    if (!topic) {
      return NextResponse.json({ error: "Topic is required" }, { status: 400 })
    }

    const prompt = `Generate a compelling video script for the following:

Topic: ${topic}
Tone: ${tone || "professional"}
Target Duration: ${duration || "2-3 minutes"}
Target Audience: ${audience || "general"}
Style: ${style || "informative"}

Requirements:
- Create an engaging hook in the first 10 seconds
- Structure with clear introduction, main points, and conclusion
- Include natural pauses for visual elements
- Make it conversational and easy to understand
- Optimize for ${duration || "2-3 minutes"} of spoken content
- Add [PAUSE] markers where visual transitions should occur

Format the script with clear sections and timing cues.`

    const { text } = await generateText({
      model: openai("gpt-4o"),
      prompt,
      maxTokens: 1500,
    })

    // Estimate reading time (average 150 words per minute)
    const wordCount = text.split(" ").length
    const estimatedDuration = Math.ceil((wordCount / 150) * 60) // in seconds

    return NextResponse.json({
      script: text,
      wordCount,
      estimatedDuration,
      suggestions: [
        "Consider adding more emotional hooks",
        "Include call-to-action at the end",
        "Add specific examples or statistics",
      ],
    })
  } catch (error) {
    console.error("Script generation error:", error)
    return NextResponse.json({ error: "Failed to generate script" }, { status: 500 })
  }
}
