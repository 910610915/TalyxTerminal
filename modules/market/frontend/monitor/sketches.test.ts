import {describe,expect,it} from "vitest";
import {revise,validBook,visibleMarks,type Mark} from "./sketches";
import {restoreViews} from "./views";
import {group} from "./layout";

const mark:Mark={id:"a",slot:"0",tool:"hline",points:[{price:5,time:1}],sync:"layout"};
const history={past:[],future:[]};
describe("monitor drawings",()=>{
  it("shares edits, undo, redo and separates a detached drawing",()=>{
    const added=revise([],history,"0",{id:"a",item:mark})!;
    const moved=revise(added.items,added,"1",{id:"a",item:{...mark,points:[{price:6,time:1}]}})!;
    expect(visibleMarks(moved.items,"0")[0].points[0].price).toBe(6);
    const undone=revise(moved.items,moved,"0","undo")!;
    expect(undone.items).toEqual([mark]);
    const redone=revise(undone.items,undone,"0","redo")!;
    expect(redone.items).toEqual(moved.items);
    const local=revise(redone.items,redone,"2",{id:"a",item:{...mark,sync:null}})!;
    expect(visibleMarks(local.items,"0")).toEqual([]);
    expect(visibleMarks(local.items,"2")).toHaveLength(1);
    expect(revise(local.items,local,"2",{id:"a",item:null})!.items).toEqual([]);
  });
  it("restores old layouts, drops unknown symbols and malformed points",()=>{
    const tree=group(["a","b"]), views=restoreViews(tree);
    expect(views.syncDrawings).toBe(true);
    const book={day:1,items:[mark]};
    const restored=restoreViews(tree,{...views,syncDrawings:false,drawings:{a:book,c:book}});
    expect(restored.drawings).toEqual({a:book});
    expect(restored.syncDrawings).toBe(false);
    expect(validBook({...book,items:[{...mark,points:[]}]})).toBe(false);
  });
});
