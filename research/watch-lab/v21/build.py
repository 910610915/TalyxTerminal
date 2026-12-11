from inputs_local import *
data=read(ROOT/'replay.json')
template=(ROOT/'view.html').read_text(encoding='utf-8-sig')
template=template.replace('#rail{overflow:auto','#rail{position:relative;overflow:auto').replace("b.offsetTop-b.parentElement.offsetTop-100","b.offsetTop-100")
(ROOT/'report.html').write_text(template.replace('__DATA__',json.dumps(data,ensure_ascii=False,separators=(',',':'),allow_nan=False).replace('</','<\\/')),encoding='utf8')
