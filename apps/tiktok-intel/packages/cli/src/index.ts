#!/usr/bin/env node

import { Command } from 'commander';
import * as dotenv from 'dotenv';
import * as path from 'path';
import { registerScrapeCommands } from './commands/scrape';
import { registerDbCommands } from './commands/db';
import { registerAnalyzeCommands } from './commands/analyze';
import { registerGenerateCommands } from './commands/generate';
import { registerPipelineCommands } from './commands/pipeline';
import { registerIntelCommands } from './commands/intel';

// Load .env from project root
dotenv.config({ path: path.resolve(process.cwd(), '.env') });

const program = new Command();

program
  .name('tiktok-intel')
  .description('TikTok Creative Intelligence — reverse-engineer winning content, generate AI-powered creative briefs')
  .version('0.1.0');

// Register command groups
registerScrapeCommands(program);
registerDbCommands(program);
registerAnalyzeCommands(program);
registerGenerateCommands(program);
registerPipelineCommands(program);
registerIntelCommands(program);

program.parse();
