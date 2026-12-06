import { afterEach, describe, expect, it, vi } from "vitest";
import { handleSp98Action } from "../src/shitposts98";

const ITEM = "20261206104225219784-00-2eee3d";

class MemoryKV {
  data = new Map<string, string>();
  async get(k: string) { return this.data.get(k) ?? null; }
  async put(k: string, v: string) { this.data.set(k, v); }
  async delete(k: string) { this.data.delete(k); }
}

const payload = {
  user: { id: "U1" },
  channel: { id: "C9" },
  message: {
    ts: "1.2",
    blocks: [
      { type: "image", block_id: "img", image_url: "https://raw.example/x.jpg", alt_text: "a", image_width: 1 },
      { type: "actions", block_id: "sp98_review", elements: [] },
    ],
  },
};

function mock(status = 204) {
  const calls: { url: string; body: string }[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    calls.push({ url: String(url), body: String(init?.body ?? "") });
    if (String(url).includes("api.github.com")) return new Response(null, { status });
    return new Response(JSON.stringify({ ok: true }), { status: 200 });
  }));
  return calls;
}

afterEach(() => vi.unstubAllGlobals());

describe("shitposts98 buttons", () => {
  it("dispatches review.yml once and removes the buttons", async () => {
    const calls = mock();
    const env = { SLACK_BOT_TOKEN: "x", SP98_GITHUB_TOKEN: "g", STATE: new MemoryKV() as unknown as KVNamespace };
    await handleSp98Action(env, "sp98_approve", ITEM, payload);
    await handleSp98Action(env, "sp98_reject", ITEM, payload); // 두 번째 클릭은 무시
    const gh = calls.filter((c) => c.url.includes("api.github.com"));
    expect(gh).toHaveLength(1);
    expect(gh[0].url).toContain("/repos/plt8172/shitposts98/actions/workflows/review.yml/dispatches");
    expect(JSON.parse(gh[0].body)).toEqual({ ref: "main", inputs: { item: ITEM, decision: "approve", user: "U1" } });
    const update = JSON.parse(calls.find((c) => c.url.includes("chat.update"))!.body);
    expect(update.blocks.some((b: { type: string }) => b.type === "actions")).toBe(false);
    expect(update.blocks[0]).toEqual({ type: "image", block_id: "img", image_url: "https://raw.example/x.jpg", alt_text: "a" });
  });

  it("ignores malformed values and lets a failed dispatch be retried", async () => {
    const calls = mock(404);
    const kv = new MemoryKV();
    const env = { SLACK_BOT_TOKEN: "x", SP98_GITHUB_TOKEN: "g", STATE: kv as unknown as KVNamespace };
    await handleSp98Action(env, "sp98_approve", "../../etc", payload);
    expect(calls).toHaveLength(0);
    await handleSp98Action(env, "sp98_approve", ITEM, payload);
    expect(kv.data.size).toBe(0);
    expect(calls.at(-1)!.body).toContain("처리하지 못했어요");
  });
});
