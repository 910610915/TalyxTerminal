import {it, expect} from "vitest";
import {statementRows} from "./StatementBrief";
import type {FundamentalView} from "../public/ts/types";

const symbol="000425.SZ";
const asOf="2026-12-12T00:00:00Z";
const ns=(date:string)=>String(BigInt(Date.parse(date))*1000000n);
function sample():FundamentalView {
  return {symbol,asOfNs:ns(asOf),periodEnd:"2026-09-30",checks:[],extensions:[],standard:[
    {scope:"standard",metric:"net_income_q",periodKind:"FQ",value:"-234000000",unit:"CNY",currency:"CNY",
      periodEnd:ns("2026-09-29T16:00:00Z"),knownAt:ns(asOf),revision:0}
  ]} as unknown as FundamentalView;
}
it("keeps quarter, currency and sign",()=>{
  expect(statementRows(sample(),symbol,asOf)).toEqual([{label:"单季归母",amount:"-2.34"}]);
});
it("rejects mismatched period, source, unit and duplicates",()=>{
  for(const patch of [{periodKind:"YTD"},{unit:"ratio"},{currency:"USD"},{scope:"extension"},{periodEnd:"123"},{value:"NaN"}]){
    const x=sample();Object.assign(x.standard[0]!,patch);
    expect(statementRows(x,symbol)).toEqual([]);
  }
  const x=sample(); x.standard.push(x.standard[0]!);expect(statementRows(x,symbol)).toEqual([]);
});
it("prevents look-ahead and carry-over between symbols",()=>{
  const v=sample();
  expect(statementRows(v,"600036.SH")).toEqual([]);
  expect(statementRows(v,symbol,"2026-10-01T00:00:00Z")).toEqual([]);
  v.standard[0]!.knownAt=String(BigInt(v.asOfNs)+1n);
  expect(statementRows(v,symbol,asOf)).toEqual([]);
  const x=sample(); x.firstSeenMs=Date.parse(asOf)+1;expect(statementRows(x,symbol,asOf)).toEqual([]);
});
it("suppresses conflicting fields",()=>{
  const v=sample();v.checks=[{match:false} as FundamentalView["checks"][number]];
  expect(statementRows(v,symbol)).toEqual([]);
});
