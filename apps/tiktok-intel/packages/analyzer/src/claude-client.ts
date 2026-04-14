import Anthropic from '@anthropic-ai/sdk';

let client: Anthropic | null = null;

export function getClaudeClient(apiKey: string): Anthropic {
  if (!client) {
    client = new Anthropic({ apiKey });
  }
  return client;
}

export interface ClaudeCallOptions {
  model: string;
  apiKey: string;
  maxTokens?: number;
}

/**
 * Call Claude with a tool-use pattern to get structured JSON output.
 * This is more reliable than asking for JSON in the prompt.
 */
export async function callWithTool<T>(
  systemPrompt: string,
  userPrompt: string,
  tool: { name: string; description: string; input_schema: any },
  options: ClaudeCallOptions
): Promise<T> {
  const claude = getClaudeClient(options.apiKey);

  const response = await claude.messages.create({
    model: options.model,
    max_tokens: options.maxTokens || 4096,
    system: systemPrompt,
    messages: [{ role: 'user', content: userPrompt }],
    tools: [tool],
    tool_choice: { type: 'tool', name: tool.name },
  });

  // Extract the tool use result
  for (const block of response.content) {
    if (block.type === 'tool_use' && block.name === tool.name) {
      return block.input as T;
    }
  }

  throw new Error(`Claude did not return expected tool use: ${tool.name}`);
}
