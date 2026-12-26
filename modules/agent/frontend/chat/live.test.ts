import { expect, it } from "vitest";
import { installLanguage } from "@talyx/sdk";
import zhCN from "../../locales/zh-CN.json";
import type { AgentCard, Turn } from "../data/types";
import { changeKindLabel, changeLabel, chatChoicesUpdate, chatItems, newChatChoices } from "./live";

it("shows one disclosure per turn and expands all of that turn's work in time order", () => {
  const turn = (id: string, at: number): Turn => ({id, createdAt:at, startedAt:at, finishedAt:at+12,
    state:"completed", conversationId:"chat", workspaceId:"ws", text:"Question", error:null, wake:{kind:"user"}, inbox:[]});
  const thought = (turnId: string, id: string, at: number): AgentCard => ({type:"thinking", turnId, id,
    text:id, startedAt:at, finishedAt:at+1, createdAt:at, updatedAt:at+1, orderKey:id});
  const tool: AgentCard = {id:"calls", type:"process_group", turnId:"one", title:"Working", createdAt:2,
    updatedAt:10, orderKey:"calls", steps:[2, 9].map(at=>({id:"step"+at, title:"Read", details:{},
      state:at === 9 ? "failed" : "completed", startedAt:at, finishedAt:at+1, orderKey:String(at), createdAt:at, updatedAt:at+1}))};
  const items = chatItems({turns:[turn("one",0),turn("two",20)],
    cards:[tool, thought("one","reason",5), thought("two","next",22)]});
  expect(items.map(item=>item.id)).toEqual(["work_one","work_two"]);
  const first = items[0];
  expect(first.kind === "work" && [first.seconds,first.running,first.steps.map(step=>step.id)]).toEqual([12,false,["step2","reason","step9"]]);
});

it("leaves the model's closing text to the answer and folds thinking to one line", () => {
  const turn: Turn = {id:"one", createdAt:0, startedAt:0, finishedAt:9, state:"completed", conversationId:"chat",
    workspaceId:"ws", text:"Question", error:null, wake:{kind:"user"}, inbox:[]};
  const model: AgentCard = {id:"model_one", type:"process_group", turnId:"one", title:"Working", createdAt:1, updatedAt:8,
    orderKey:"m", steps:[{id:"note", title:"Model response", details:{text:"See [the page](https://x.test)"},
      state:"completed", startedAt:8, finishedAt:8, orderKey:"8", createdAt:8, updatedAt:8}]};
  const thinking: AgentCard = {type:"thinking", turnId:"one", id:"t", text:"Long reasoning", startedAt:2, finishedAt:3,
    createdAt:2, updatedAt:3, orderKey:"t"};
  const answer = {id:"a", type:"answer", role:"assistant", turnId:"one", text:"See the page", modelStepId:"note", references:[], sources:[]} as unknown as AgentCard;
  const progress = {...model, id:"model_note", steps:[{...model.steps[0], id:"progress", details:{text:"I found two records."}, startedAt:1}]};
  for (const finalText of ["See the page", "See [the page](https://x.test)"]) {
    const [work] = chatItems({turns:[turn], cards:[progress, model, thinking, {...answer, text:finalText} as AgentCard]});
    expect(work.kind === "work" && work.steps.map(step => [step.id, step.note ?? false, step.detail]))
      .toEqual([["progress", true, undefined], ["t", false, "Long reasoning"]]);
  }
});

it("a new chat takes the thinking level the settings keep for its default model", () => {
  const models = [{id:"flash",name:"Research model",connection:"DeepSeek",window:128000,levels:["low","high"],defaultLevel:"high"},
    {id:"other",name:"other",connection:"X",window:8000,levels:[],defaultLevel:""}];
  const defaults = {modelId:"flash",defaultPermission:"read_only",summaryModelId:null,childModelId:null,childThinking:null,
    childrenEnabled:false,memoryEnabled:true,modelThinking:{flash:"low"}} as const;
  expect(newChatChoices({...defaults, modelThinking:{...defaults.modelThinking}}, models))
    .toEqual({model:"flash",thinking:"low",permission:"read_only",subagents:false,plan:false});
  // Nothing kept for the model: its own default level.
  expect(newChatChoices({...defaults, modelThinking:{}}, models).thinking).toBe("high");
  expect(chatChoicesUpdate(newChatChoices({...defaults, modelThinking:{flash:"low"}}, models)).thinking).toEqual({effort:"low"});
});
it("a message added to a running turn sits between the work before and after it; one the stopped turn never read says so", () => {
  const turn = (state: Turn["state"], inbox: string[]): Turn => ({id:"t", createdAt:0, startedAt:0, finishedAt:50, state, conversationId:"chat",
    workspaceId:"ws", text:"Monthly returns for five names", error:null, wake:{kind:"user"}, inbox:inbox.map(messageId => ({messageId}))});
  const user = (id: string, at: number, text: string) => ({id, type:"answer", role:"user", turnId:"t", text, references:[], sources:[],
    view:null, attachments:[], createdAt:at, updatedAt:at, orderKey:String(at)}) as unknown as AgentCard;
  const steps: AgentCard = {id:"process_t", type:"process_group", turnId:"t", title:"Working", createdAt:1, updatedAt:40, orderKey:"p",
    steps:[5, 30].map(at => ({id:"s"+at, title:"Read", details:{}, state:"completed", startedAt:at, finishedAt:at+1, orderKey:String(at), createdAt:at, updatedAt:at+1}))};
  const cards = [user("user_t", 0, "Monthly returns for five names"), steps, user("user_x", 12, "Only BTC and NVDA")];
  const items = chatItems({turns:[turn("cancelled", [])], cards});
  expect(items.map(item => item.id)).toEqual(["user_t", "work_t", "user_x", "work_t_1"]);
  const [, before, , after] = items;
  expect(before.kind === "work" && [before.steps.map(s => s.id), before.interrupted]).toEqual([["s5"], false]);
  expect(after.kind === "work" && [after.steps.map(s => s.id), after.interrupted]).toEqual([["s30"], true]);
  const unread = chatItems({turns:[turn("cancelled", ["user_x"])], cards}).find(item => item.id === "user_x");
  expect(unread?.kind === "user" && unread.undelivered).toBe(true);
});

it("marks a turn the chat's schedule started and says when a waiting approval expires", () => {
  const turn: Turn = {id:"t", createdAt:3600, startedAt:3600, finishedAt:null, state:"waiting_approval", conversationId:"chat",
    workspaceId:"ws", text:"Morning check", error:null, wake:{kind:"schedule", routine:"Morning check"}, inbox:[]};
  const approval = {id:"approval_1", type:"approval", turnId:"t", version:1, conversationId:"chat", childRunId:null, toolCallId:"c",
    callId:"c", action:"example.write_note", input:{}, proposal:{risks:["write"]}, state:"waiting", decision:null, reason:"",
    createdAt:3601, expiresAt:5400} as unknown as AgentCard;
  const items = chatItems({turns:[turn], cards:[approval]});
  expect(items.map(item => item.kind)).toEqual(["wake", "approval"]);
  expect(items[0].kind === "wake" && items[0].wake).toEqual({kind:"schedule", routine:"Morning check"});
  expect(items[1].kind === "approval" && items[1].expires).toBe(5400);
});

it("enables Retry on failed error cards carrying turnId and preserves source published dates", () => {
  const failedTurn: Turn = {id:"turn-err", createdAt:10, startedAt:10, finishedAt:12, state:"failed", conversationId:"chat",
    workspaceId:"ws", text:"Run", error:null, wake:{kind:"user"}, inbox:[]};
  const errorCard = {id:"error_turn-err", type:"error", turnId:"turn-err", code:"provider_error", message:"Upstream 500",
    createdAt:12, updatedAt:12, orderKey:"12"} as unknown as AgentCard;
  const answerCard = {id:"ans_1", type:"answer", role:"assistant", turnId:"turn-err", text:"See source",
    references:[], sources:[{id:"s1", url:"https://example.com/news", title:"Report", publishedAt:"2026-11-30"}],
    view:null, attachments:[], createdAt:11, updatedAt:11, orderKey:"11"} as unknown as AgentCard;
  const items = chatItems({turns:[failedTurn], cards:[answerCard, errorCard]});
  const err = items.find(i => i.kind === "error");
  expect(err && err.kind === "error" && err.retry).toBe(true);
  const ans = items.find(i => i.kind === "answer");
  expect(ans && ans.kind === "answer" && ans.sources?.[0]?.published).toBe("2026-11-30");
});

it("clears the retried turn's terminal card while preserving other errors and showing a fresh failure", () => {
  const turn: Turn = {id:"t", state:"failed", startedAt:1, createdAt:1, finishedAt:2, conversationId:"c",
    workspaceId:"ws", text:"Analyze", error:null, wake:{kind:"user"}, inbox:[]};
  const card: AgentCard = {id:"error_t", type:"error", turnId:"t", code:"provider_error", message:"Balance exhausted",
    createdAt:2, updatedAt:2, orderKey:"2", details:null};
  const other = {...turn, id:"prior"};
  const prior = {...card, id:"error_prior", turnId:"prior"};
  for (const state of ["queued", "running", "waiting_approval", "completed", "cancelled"] as const) {
    const items = chatItems({turns:[other, {...turn, state}], cards:[prior, card]});
    expect(items.map(item => item.id)).toEqual(["error_prior"]);
  }
  const items = chatItems({turns:[turn], cards:[{...card, message:"New failure"}]});
  expect(items).toMatchObject([{id:"error_t", title:"New failure", retry:true}]);
});

it("hides successful experience recording steps and places quiet experience-note tail after the answer", () => {
  const turn: Turn = {id:"t-exp", createdAt:0, startedAt:0, finishedAt:5, state:"completed", conversationId:"bot-conv",
    workspaceId:"ws", text:"Compare runs", error:null, wake:{kind:"user"}, inbox:[]};
  const proc: AgentCard = {id:"process_t-exp", type:"process_group", turnId:"t-exp", title:"Working", createdAt:1, updatedAt:3,
    orderKey:"1", steps:[
      {id:"s1", title:"Experience record ledger", action:"experience_record_ledger", details:{effects:["write"]},
        state:"completed", startedAt:1, finishedAt:2, orderKey:"1", createdAt:1, updatedAt:2},
      {id:"s2", title:"Experience record lesson", action:"experience_record_lesson", details:{effects:["write"]},
        state:"completed", startedAt:2, finishedAt:3, orderKey:"2", createdAt:2, updatedAt:3},
    ]};
  const noteCard = {id:"exp_note_1", type:"experience_note", turnId:"t-exp", botId:"b1", file:"ledger", label:"run-1",
    createdAt:2, updatedAt:2, orderKey:"2"} as unknown as AgentCard;
  const answerCard = {id:"ans_exp", type:"answer", role:"assistant", turnId:"t-exp", text:"Comparison complete.",
    references:[], sources:[], view:null, attachments:[], createdAt:4, updatedAt:4, orderKey:"4"} as unknown as AgentCard;
  const items = chatItems({turns:[turn], cards:[proc, noteCard, answerCard]});
  expect(items.map(i => i.kind)).toEqual(["answer", "experience-note"]);
  expect(items[1].kind === "experience-note" && [items[1].botId, items[1].file]).toEqual(["b1", "ledger"]);
});

it("humanizes non-file changes card labels while preserving file names and translates change.what in zh-CN", () => {
  installLanguage("en", {});
  expect(changeKindLabel("created")).toBe("Created");
  expect(changeKindLabel("updated")).toBe("Updated");
  expect(changeKindLabel("deleted")).toBe("Deleted");

  expect(changeLabel({ label: "Chart · Add to watchlist", objectId: null, openTarget: null, action: "chart.add_to_watchlist" }))
    .toBe("Chart · Add to watchlist");
  expect(changeLabel({ label: "market.write_watchlist", objectId: null, openTarget: null }))
    .toBe("Market · Write watchlist");
  expect(changeLabel({ label: "platform.settings.write", objectId: null, openTarget: null }))
    .toBe("Settings write");
  // File names and module object labels with objectId/openTarget are never mangled
  expect(changeLabel({ label: "report.md", objectId: "/workspace/report.md", openTarget: null }))
    .toBe("report.md");
  expect(changeLabel({
    label: "my_ind.py",
    objectId: "file:///workspace/my_ind.py",
    openTarget: { module: "developer", panelType: "main", objectId: "file:my_ind.py" },
  })).toBe("my_ind.py");

  const turn: Turn = {id:"t-chg", createdAt:0, startedAt:0, finishedAt:2, state:"completed", conversationId:"chat",
    workspaceId:"ws", text:"Edit", error:null, wake:{kind:"user"}, inbox:[]};
  const changesCard: AgentCard = {
    id: "changes_t-chg",
    type: "changes",
    turnId: "t-chg",
    undone: false,
    createdAt: 1,
    updatedAt: 1,
    orderKey: "1",
    items: [
      { callId: "c1", objectId: null, label: "chart.add_to_watchlist", kind: "updated", reversible: false, openTarget: null },
      { callId: "c2", objectId: "/workspace/big.bin", label: "big.bin", kind: "created", reversible: false, openTarget: null },
    ],
  };
  const [item] = chatItems({ turns: [turn], cards: [changesCard] });
  expect(item.kind).toBe("changes");
  if (item.kind === "changes") {
    expect(item.changes.map(c => [c.label, c.what, c.reversible])).toEqual([
      ["Chart · Add to watchlist", "updated", false],
      ["big.bin", "created", false],
    ]);
  }

  try {
    installLanguage("zh-CN", {
      agent: zhCN,
      market: { Market: "行情", Delete: "删除" },
      chart: { Chart: "图表", Create: "创建" },
    });
    expect(changeKindLabel("created")).toBe("已创建");
    expect(changeKindLabel("updated")).toBe("已更新");
    expect(changeKindLabel("deleted")).toBe("已删除");
    // Multi-part actions in zh-CN must NOT drop resource nouns when the verb segment exists in locale
    expect(changeLabel({ label: "Market · Watchlists delete", objectId: null, openTarget: null, action: "market.watchlists.delete" }))
      .toBe("行情 · Watchlists delete");
    expect(changeLabel({ label: "Chart · Alerts create", objectId: null, openTarget: null, action: "chart.alerts.create" }))
      .toBe("图表 · Alerts create");
    // Single-part native actions localize dynamically on language change
    expect(changeLabel({ label: "write_file", objectId: null, openTarget: null, action: "write_file" }))
      .toBe(zhCN["Write file"]);
  } finally {
    installLanguage("en", {});
  }
});
