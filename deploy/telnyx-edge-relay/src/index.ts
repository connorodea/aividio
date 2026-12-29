import { handle, type RelayEnv } from "./relay.ts";

export default {
  async fetch(req: Request, env: RelayEnv): Promise<Response> {
    return handle(req, env, (input, init) => fetch(input, init));
  },
};
