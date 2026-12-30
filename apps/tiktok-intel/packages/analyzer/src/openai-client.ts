import OpenAI from 'openai';

let client: OpenAI | null = null;

export function getOpenAIClient(apiKey: string): OpenAI {
  if (!client) {
    client = new OpenAI({ apiKey });
  }
  return client;
}

export interface AICallOptions {
  model: string;
  apiKey: string;
  maxTokens?: number;
}

/**
 * Call OpenAI with function calling to get structured JSON output.
 * Uses tool_choice to force the model into the expected schema.
 */
export async function callWithTool<T>(
  systemPrompt: string,
  userPrompt: string,
  tool: { name: string; description: string; input_schema: any },
  options: AICallOptions
): Promise<T> {
  const openai = getOpenAIClient(options.apiKey);

  const response = await openai.chat.completions.create({
    model: options.model,
    max_tokens: options.maxTokens || 4096,
    messages: [
      { role: 'system', content: systemPrompt },
      { role: 'user', content: userPrompt },
    ],
    tools: [
      {
        type: 'function',
        function: {
          name: tool.name,
          description: tool.description,
          parameters: tool.input_schema,
        },
      },
    ],
    tool_choice: { type: 'function', function: { name: tool.name } },
  });

  // Extract the function call result
  const message = response.choices[0]?.message;
  if (message?.tool_calls && message.tool_calls.length > 0) {
    const call = message.tool_calls[0];
    if (call.function.name === tool.name) {
      return JSON.parse(call.function.arguments) as T;
    }
  }

  throw new Error(`OpenAI did not return expected function call: ${tool.name}`);
}
