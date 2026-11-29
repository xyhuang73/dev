"""Point-in-time package metadata. Historical snapshots, with an explicitly labelled optional industry reconstruction."""
from functools import lru_cache

import duckdb
import pandas as pd
from quant.data.localdata_market import _connect


class SnapshotMetadata:
    def __init__(self, fail, clock, *, carry=True, connect=_connect, reconstruct=False):
        self.fail, self.clock, self.carry, self.connect = fail, clock, carry, connect
        self.reconstruct = carry and reconstruct
        self.unmatched = {}
        self.rebuilt = {}
        self.samples = {}
        self.missing = {}
        self.ambiguous = {}

    def _day(self, date):
        today = pd.Timestamp(self.clock()).date()
        day = pd.Timestamp(date).date() if date is not None else today
        if day > today: self.fail(f'禁止查询回测时钟 {today} 之后的快照：{day}')
        return day

    @staticmethod
    def local(code):
        return code.replace('.XSHE','.SZ').replace('.XSHG','.SH').replace('.XBSE','.BJ')

    @staticmethod
    def jq(code):
        s,ex=code.rsplit('.',1)
        if ex not in ('SZ','SH','BJ'): raise ValueError(f'未适配成分交易所：{code}')
        return s+'.'+{'SZ':'XSHE','SH':'XSHG','BJ':'XBSE'}[ex]

    def _query(self, sql, args):
        try:
            with self.connect() as c: return c.execute(sql,args).fetchall()
        except duckdb.CatalogException as exc:
            self.fail(f'本地申万/指数资料包未导入对应数据，请导入“策略必需”：{exc}')

    @lru_cache(maxsize=512)
    def _sample(self, index, day):
        op = '<=' if self.carry else '='
        sql = f'select max(day) from pack_members where symbol=? and day{op}?' if index else f'select max(day) from pack_industries where day{op}?'
        sample=self._query(sql, [index,day] if index else [day])[0][0]
        key=f'{index or "申万行业"} @ {day}'
        if not sample:
            first,last = self._coverage(index)
            if index is None and self.reconstruct and first and day < first:
                self.rebuilt[key] = f'后期资料回溯：{first} 至 {last}，按纳入/剔除日过滤，非当时可见'
                print(f'资料包：{key} → {self.rebuilt[key]}', flush=True)
                return None
            coverage = f'已导入快照范围 {first} 至 {last}' if first else '未导入该项快照'
            msg = (f'{index or "申万行业归属"}：{day} 没有可用的{"当日或更早" if self.carry else "当日"}快照；'
                   f'{coverage}；不使用未来资料。')
            self.missing[key] = msg
            self.fail(msg)
        self.samples[key]=str(sample)
        print(f'资料包：{key} → {sample}'+('（向前沿用，非当日确认）' if sample!=day else ''), flush=True)
        return sample

    @lru_cache(maxsize=64)
    def _coverage(self, index):
        if index:
            return self._query('select min(day),max(day) from pack_members where symbol=?', [index])[0]
        return self._query('select min(day),max(day) from pack_industries', [])[0]

    def get_index_stocks(self, index_symbol, date=None):
        index=self.local(index_symbol); sample=self._sample(index,self._day(date))
        rows=self._query('select member from pack_members where symbol=? and day=? order by member',[index,sample])
        try: return [self.jq(r[0]) for r in rows]
        except ValueError as e: self.fail(str(e))

    @lru_cache(maxsize=2)
    def _intervals(self, sample):
        # Import quarantines same-key alternatives separately. In approximate mode keep
        # them, not an arbitrary winner. A real past snapshot must not borrow later rows.
        tables = ['pack_industries']
        if self._query("select count(*) from information_schema.tables where table_name='pack_industry_conflicts'", [])[0][0]:
            tables.append('pack_industry_conflicts')
        columns = 'symbol,in_date,out_date,l1_code,l1_name,l2_code,l2_name,l3_code,l3_name'
        where = ' where day=?' if sample is not None else ''
        sql = ' union '.join(f'select distinct {columns} from {table}{where}' for table in tables)
        return self._query(sql + ' order by symbol,l2_code,l2_name,l1_code,l3_code', [sample]*len(tables) if where else [])

    @lru_cache(maxsize=8)
    def _effective(self, sample, day):
        options, reasons = {}, {}
        for symbol, begin, end, *fields in self._intervals(sample):
            if begin is None or begin > day or (end is not None and end <= day):
                reason = ('缺少纳入日期' if begin is None else '纳入晚于查询日' if begin > day else '已于查询日或之前剔除')
                reasons.setdefault(symbol, set()).add(reason)
                continue
            if not fields[2] or not fields[3]:
                reasons.setdefault(symbol, set()).add('有效记录缺二级行业代码或名称')
                continue
            path = {f'sw_l{i+1}': dict(industry_code=(fields[2*i] or '').split('.')[0],
                                        industry_name=fields[2*i+1]) for i in range(3)}
            paths = options.setdefault(symbol, [])
            if path not in paths:
                paths.append(path)
        result = {}
        multiple = {}
        for symbol, paths in options.items():
            # Keep the original single-path JQ contract; the strategy uses all L2 options.
            l2s = list({(p['sw_l2']['industry_code'],p['sw_l2']['industry_name']): p['sw_l2'] for p in paths}.values())
            result[symbol] = dict(paths[0], sw_l2_options=l2s)
            if len(l2s)>1:
                multiple[symbol] = l2s
        if multiple:
            self.ambiguous[f'申万行业 @ {day}'] = {'来源': str(sample) if sample else '后期资料回溯', '保留多个二级行业': multiple}
        return result, reasons

    @lru_cache(maxsize=16)
    def _universe(self,sample,day):
        if self.reconstruct:
            return self._effective(sample,day)[0]
        rows=self._query('''select symbol,l1_code,l1_name,l2_code,l2_name,l3_code,l3_name from pack_industries
            where day=? and in_date<=? and (out_date is null or out_date>?) order by symbol''',[sample,day,day])
        result={}; conflicts=set()
        for s,*fields in rows:
            if s in result:
                conflicts.add(s)
                continue
            result[s]={f'sw_l{i+1}':dict(industry_code=fields[2*i].split('.')[0],industry_name=fields[2*i+1]) for i in range(3)}
        if conflicts:
            # Overlaps with different in_dates may survive import-time business-key validation.
            # Do not arbitrarily pick an industry, or discard the rest of the universe.
            for symbol in conflicts:
                del result[symbol]
            self.ambiguous[f'申万行业 @ {day}'] = {'快照': str(sample), '排除的股票': sorted(conflicts)}
            print(f'资料包：{day} 排除 {len(conflicts)} 只行业归属区间重叠的股票（快照 {sample}）', flush=True)
        if not result: self.fail(f'{sample} 没有有效行业归属')
        return result

    def get_industry(self,security,date=None):
        day=self._day(date)
        sample=self._sample(None,day)
        rows=self._universe(sample,day)
        codes=[security] if isinstance(security,str) else security
        if self.reconstruct:
            reasons = self._effective(sample,day)[1]
            for code in codes:
                symbol = self.local(code)
                if symbol not in rows:
                    why = reasons.get(symbol, {'所有已导入快照均无该代码' if sample is None else '选定历史快照无该代码'})
                    self.unmatched.setdefault(str(day), {})[code] = '；'.join(sorted(why))
        return {s:rows[self.local(s)] for s in codes if self.local(s) in rows}

    def get_industries(self,name='sw_l1',date=None):
        if name not in ('sw_l1','sw_l2','sw_l3'): self.fail(f'不支持的行业分类：{name}')
        day=self._day(date); sample=self._sample(None,day); universe=self._universe(sample,day)
        if sample is None:
            # Reconstructed memberships may span classification versions. Expose only
            # observed industries; do not label the complete later catalogue as historical.
            idx = int(name[-1])-1
            pairs = {(f[2*idx].split('.')[0], f[2*idx+1]) for _,begin,end,*f in self._intervals(None)
                     if begin and begin<=day and (not end or end>day) and f[2] and f[3] and f[2*idx] and f[2*idx+1]}
            return pd.DataFrame(sorted(pairs),columns=['code','name']).set_index('code')
        # Match the actually observed classification, not a later catalogue by default.
        observed={(v['sw_l2']['industry_code'],v['sw_l2']['industry_name']) for v in universe.values()}
        rows=self._query('select version,level,symbol,name from pack_classification',[])
        versions={v for v,*_ in rows}; compatible=[v for v in versions if observed <= {(s.split('.')[0],n) for ver,l,s,n in rows if ver==v and l=='L2'}]
        if len(compatible)!=1: self.fail(f'{sample} 行业归属无法唯一匹配申万分类版本：{compatible}')
        return pd.DataFrame([(s.split('.')[0],n) for v,l,s,n in rows if v==compatible[0] and l==name[-2:].upper()],columns=['code','name']).set_index('code').sort_index()
