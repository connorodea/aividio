import { generateText } from "ai"
import { openai } from "@ai-sdk/openai"
import { type NextRequest, NextResponse } from "next/server"

export async function POST(request: NextRequest) {
  try {
    const { script } = await request.json()

    if (!script) {
      return NextResponse.json({ error: "Script is required" }, { status: 400 })
    }

    const analysisPrompt = `Analyze the following video script and provide detailed feedback:

Script:
"${script}"

Please provide analysis on:
1. Engagement level (1-10)
2. Clarity and readability
3. Estimated speaking duration
4. Tone and style assessment
5. Suggestions for improvement
6. Target audience fit
7. Call-to-action effectiveness

Format your response as a structured analysis with specific recommendations.`

    const { text } = await generateText({
      model: openai("gpt-4o"),
      prompt: analysisPrompt,
      maxTokens: 800,
    })

    // Calculate basic metrics
    const wordCount = script.split(" ").length
    const characterCount = script.length
    const estimatedDuration = Math.ceil((wordCount / 150) * 60) // 150 words per minute
    const readabilityScore = Math.max(1, Math.min(10, 10 - wordCount / 100)) // Simple readability metric

    return NextResponse.json({
      analysis: text,
      metrics: {
        wordCount,
        characterCount,
        estimatedDuration,
        readabilityScore: Math.round(readabilityScore * 10) / 10,
        sentences: script.split(/[.!?]+/).length - 1,
        paragraphs: script.split("\n\n").length,
      },
      suggestions: [
        "Consider adding more emotional hooks in the opening",
        "Break down complex sentences for better flow",
        "Add specific examples to support your points",
        "Include a stronger call-to-action at the end",
      ],
    })
  } catch (error) {
    console.error("Script analysis error:", error)
    return NextResponse.json({ error: "Failed to analyze script" }, { status: 500 })
  }
}
