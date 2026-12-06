// shitposts98 밈 승인 버튼 (같은 Slack 앱 jdnote5-bot을 같이 쓴다).
//
// shitposts98은 렌더·게시를 GitHub Actions에서 하므로 이 Worker는 버튼만 받아 넘긴다.
// 1) 같은 밈을 두 번 눌러도 한 번만 처리되게 KV에 기록하고,
// 2) 메시지에서 버튼을 바로 없애 "처리 중"으로 바꾼 뒤(버튼을 되살리지 않는다),
// 3) shitposts98의 review.yml을 workflow_dispatch로 실행한다.
// 그 뒤 승인/반려 반영, 게시, 메시지 최종 상태(게시 완료 링크 등)는 GitHub Actions가 한다.
// Instagram은 부르지 않는다.

import { Block, updateMessage } from "./slack";

export const SP98_PREFIX = "sp98_";
// 버튼 value = review 파일 이름(확장자 제외). 예: 20261206104225219784-00-2eee3d
export const SP98_ITEM_PATTERN = /^\d{20}-\d{2}-[0-9a-f]{6}$/;
const SP98_REVIEW_BLOCK_ID = "sp98_review";
const SP98_STATUS_BLOCK_ID = "sp98_status";
const DONE_TTL_S = 30 * 24 * 3600;

export interface Sp98Env {
  SLACK_BOT_TOKEN: string;
  /** fine-grained PAT: plt8172/shitposts98, Actions read/write. */
  SP98_GITHUB_TOKEN?: string;
  SP98_REPO?: string;
  STATE: KVNamespace;
}

interface Sp98Payload {
  user: { id: string };
  channel: { id: string };
  message: { ts: string; blocks: Block[] };
}

/** 버튼·상태 블록을 빼고, 이미지 블록은 chat.update가 받는 필드만 남긴다. */
function baseBlocks(blocks: Block[]): Block[] {
  return blocks
    .filter((b) => b.block_id !== SP98_REVIEW_BLOCK_ID && b.block_id !== SP98_STATUS_BLOCK_ID)
    .map((b) => {
      if (b.type !== "image") return b;
      const { type, block_id, image_url, alt_text } = b;
      return { type, block_id, image_url, alt_text } as Block;
    });
}

export async function handleSp98Action(env: Sp98Env, actionId: string, item: string, payload: Sp98Payload): Promise<void> {
  const decision = actionId === `${SP98_PREFIX}approve` ? "approve" : actionId === `${SP98_PREFIX}reject` ? "reject" : null;
  if (!decision || !SP98_ITEM_PATTERN.test(item)) return;

  const stateKey = `sp98:${item}`;
  if (await env.STATE.get(stateKey)) return; // 이미 누름
  await env.STATE.put(stateKey, decision, { expirationTtl: DONE_TTL_S });

  const channel = payload.channel.id;
  const ts = payload.message.ts;
  const user = payload.user.id;
  const base = baseBlocks(payload.message.blocks ?? []);
  const update = (status: string) =>
    updateMessage(env.SLACK_BOT_TOKEN, channel, ts, status, [
      ...base,
      { type: "context", block_id: SP98_STATUS_BLOCK_ID, elements: [{ type: "mrkdwn", text: status }] },
    ]);

  await update(decision === "approve" ? `⏳ 승인 처리 중… · <@${user}>` : `⏳ 반려 처리 중… · <@${user}>`);

  const repo = env.SP98_REPO ?? "plt8172/shitposts98";
  let error = "";
  if (!env.SP98_GITHUB_TOKEN) {
    error = "Worker에 SP98_GITHUB_TOKEN 시크릿이 없어요";
  } else {
    const res = await fetch(`https://api.github.com/repos/${repo}/actions/workflows/review.yml/dispatches`, {
      method: "POST",
      headers: {
        Authorization: `Bearer ${env.SP98_GITHUB_TOKEN}`,
        Accept: "application/vnd.github+json",
        "User-Agent": "jdnote-worker",
        "Content-Type": "application/json",
      },
      body: JSON.stringify({ ref: "main", inputs: { item, decision, user } }),
    });
    if (res.status !== 204) error = `GitHub ${res.status}`;
    console.log("sp98 dispatch", item, decision, res.status);
  }
  if (error) {
    // 다시 누를 수 있게 기록만 지운다. 버튼은 되살리지 않는다(Actions에서 review를 다시 돌리면 새 메시지가 간다).
    await env.STATE.delete(stateKey);
    await update(`⚠️ 처리하지 못했어요 (${error}). shitposts98 Actions → review → Run workflow에 item=${item}, decision=${decision}로 다시 실행해 주세요.`);
  }
}
