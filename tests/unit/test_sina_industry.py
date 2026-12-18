import json

import asyncio

from modules.market.backend.sina_industry import members


class Feed:
    async def bytes(self, *_args, **_kwargs):
        return ('var x=' + json.dumps({'new_mtc':'new_mtc,摩托车,6,1,1,1'},ensure_ascii=False)+';').encode('gb18030')

    async def json(self, *_args, params, **_kwargs):
        assert params['node'] == 'new_mtc'
        return [dict(symbol='sz000913', name='钱江摩托', changepercent='1.943'),
                dict(symbol='sh600099', name='林海股份', changepercent='-0.13'),
                dict(symbol='sz000913', name='钱江摩托', changepercent='1.943'),
                dict(symbol='bj920000', name='样本', changepercent='--'),
                dict(symbol='bad', name='错误', changepercent=0)]


def test_sina_drilldown():
    asyncio.run(check_drilldown())


async def check_drilldown():
    rows = await members(Feed(), '摩托车')
    assert [(r['code'], r['pct']) for r in rows] == [('000913.SZ', 1.943), ('600099.SH', -0.13), ('920000.BJ', None)]
    assert await members(Feed(), '摩托') == []
    assert await members(Feed(), 'new_mtc') == []
