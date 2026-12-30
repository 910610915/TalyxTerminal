//+------------------------------------------------------------------+
//|                                                  TALYXBridge.mq5 |
//|                     TALYX Cross-Platform MT5 Background Service  |
//|                                                Protocol Version 1 |
//+------------------------------------------------------------------+
#property service
#property strict
#property version   "1.00"
#property description "TALYX market data background service bridge (protocol v1)"

#define BRIDGE_PROTOCOL_VERSION  1
#define BRIDGE_ROOT_DIR          "talyx_mt5_bridge"
#define HEARTBEAT_INTERVAL_MS    500
#define INDEX_INTERVAL_MS        2000
#define LIVE_POLL_INTERVAL_MS    50
#define CLEANUP_INTERVAL_MS      15000
#define STALE_FILE_AGE_SEC       60
#define IDLE_SLEEP_MS            10
#define BIN_BATCH_ROWS           65536

#define TXB1_KIND_RATES          1
#define TXB1_KIND_TICKS_QUOTE    2
#define TXB1_KIND_TICKS_TRADE    3

//--- Binary v1 header (16 bytes, packed little-endian)
struct TxB1Header pack(1)
{
   uchar  magic[4];
   ushort kind;
   ushort flags;
   ulong  count;
};

//--- Kind 1: OHLCV bar row (64 bytes, packed little-endian)
struct TxRateRow pack(1)
{
   long   time_sec;
   double open;
   double high;
   double low;
   double close;
   double tick_volume;
   double real_volume;
   int    spread;
   int    pad;
};

//--- Kind 2: Quote tick row (32 bytes, packed little-endian)
struct TxQuoteTickRow pack(1)
{
   long   time_msc;
   double bid;
   double ask;
   int    flags;
   int    pad;
};

//--- Kind 3: Trade tick row (32 bytes, packed little-endian)
struct TxTradeTickRow pack(1)
{
   long   time_msc;
   double last;
   double volume;
   int    flags;
   int    pad;
};

//--- Global terminal identity and timing state
string g_data_path     = "";
string g_install_path  = "";
string g_common_path   = "";
string g_terminal_hash = "";
string g_bridge_dir    = "";
string g_req_dir       = "";
string g_resp_dir      = "";

long   g_clock_gmt_sec  = 0;
ulong  g_clock_gmt_tick = 0;
long   g_clock_last_ms  = 0;

string g_last_server    = "";
long   g_last_login     = -1;
bool   g_last_connected = false;
string g_instance_id    = "";
ulong  g_last_hb_tick   = 0;
string g_busy_req_id    = "";
string g_busy_op        = "";
bool   g_hb_marked_busy = false;

//--- Live quote subscription cache (live_sub.json -> live_ticks.bin)
long   g_live_seq           = -1;
long   g_live_expires_ms    = 0;
string g_live_session_id    = "";
bool   g_live_last_conn     = false;
string g_live_symbols[];
long   g_live_last_msc[];

//+------------------------------------------------------------------+
//| Monotonic UTC epoch milliseconds                                 |
//+------------------------------------------------------------------+
long NowUtcMs()
{
   long  gmt_sec = (long)TimeGMT();
   ulong tick    = GetTickCount64();
   if(g_clock_gmt_sec == 0 || gmt_sec != g_clock_gmt_sec)
   {
      g_clock_gmt_sec  = gmt_sec;
      g_clock_gmt_tick = tick;
   }
   ulong delta = tick - g_clock_gmt_tick;
   if(delta > 999)
      delta = 999;
   long ms = g_clock_gmt_sec * 1000 + (long)delta;
   if(ms < g_clock_last_ms)
      ms = g_clock_last_ms;
   else
      g_clock_last_ms = ms;
   return ms;
}

//+------------------------------------------------------------------+
//| Deterministic path normalization & 16-hex SHA-256 terminal hash  |
//+------------------------------------------------------------------+
string NormalizePathForHash(const string raw)
{
   string s = raw;
   StringTrimLeft(s);
   StringTrimRight(s);
   StringReplace(s, "\\", "/");
   while(StringLen(s) > 1 && StringSubstr(s, StringLen(s) - 1, 1) == "/")
      s = StringSubstr(s, 0, StringLen(s) - 1);
   StringToLower(s);
   return s;
}

string ComputeTerminalHash(const string data_path)
{
   string norm = NormalizePathForHash(data_path);
   uchar src[];
   int len = StringToCharArray(norm, src, 0, WHOLE_ARRAY, CP_UTF8);
   if(len > 0 && src[len - 1] == 0)
      ArrayResize(src, len - 1);
   uchar key[];
   uchar digest[];
   int encoded = CryptEncode(CRYPT_HASH_SHA256, src, key, digest);
   if(encoded >= 8 && ArraySize(digest) >= 8)
   {
      string hex = "";
      for(int i = 0; i < 8; i++)
         hex += StringFormat("%02x", digest[i]);
      return hex;
   }
   // Deterministic FNV-1a fallback if crypto provider is unavailable.
   ulong h = 14695981039346656037ULL;
   int sz = ArraySize(src);
   for(int i = 0; i < sz; i++)
   {
      h ^= (ulong)src[i];
      h *= 1099511628211ULL;
   }
   return StringFormat("%08x%08x", (uint)(h >> 32), (uint)(h & 0xFFFFFFFF));
}

//+------------------------------------------------------------------+
//| UTF-8 atomic file helpers (FILE_COMMON)                          |
//+------------------------------------------------------------------+
bool WriteUtf8ToHandle(const int fh, const string text)
{
   if(StringLen(text) == 0)
      return true;
   uchar buf[];
   int len = StringToCharArray(text, buf, 0, WHOLE_ARRAY, CP_UTF8);
   if(len <= 0)
      return false;
   if(buf[len - 1] == 0)
      len--;
   if(len <= 0)
      return true;
   return FileWriteArray(fh, buf, 0, len) == (uint)len;
}

bool AtomicMoveCommon(const string tmp_rel, const string dst_rel)
{
   for(int attempt = 0; attempt < 8; attempt++)
   {
      if(FileMove(tmp_rel, FILE_COMMON, dst_rel, FILE_COMMON | FILE_REWRITE))
         return true;
      Sleep(2);
   }
   FileDelete(tmp_rel, FILE_COMMON);
   return false;
}

bool WriteUtf8Atomic(const string dst_rel, const string content, const string tmp_suffix = ".tmp")
{
   string tmp_rel = dst_rel + tmp_suffix;
   int fh = FileOpen(tmp_rel, FILE_WRITE | FILE_BIN | FILE_COMMON);
   if(fh == INVALID_HANDLE)
      return false;
   bool ok = WriteUtf8ToHandle(fh, content);
   FileClose(fh);
   if(!ok)
   {
      FileDelete(tmp_rel, FILE_COMMON);
      return false;
   }
   return AtomicMoveCommon(tmp_rel, dst_rel);
}

bool ReadUtf8Common(const string rel_path, string &out_text)
{
   out_text = "";
   int fh = FileOpen(rel_path, FILE_READ | FILE_BIN | FILE_COMMON | FILE_SHARE_READ | FILE_SHARE_WRITE);
   if(fh == INVALID_HANDLE)
      return false;
   ulong sz = FileSize(fh);
   if(sz == 0)
   {
      FileClose(fh);
      return true;
   }
   if(sz > 32 * 1024 * 1024)
   {
      FileClose(fh);
      return false;
   }
   uchar buf[];
   ArrayResize(buf, (int)sz);
   uint read_n = FileReadArray(fh, buf, 0, (int)sz);
   FileClose(fh);
   if(read_n == 0)
      return false;
   out_text = CharArrayToString(buf, 0, (int)read_n, CP_UTF8);
   return true;
}

//+------------------------------------------------------------------+
//| JSON serialization helpers                                       |
//+------------------------------------------------------------------+
string JsonEscape(const string s)
{
   string out = "";
   int n = StringLen(s);
   for(int i = 0; i < n; i++)
   {
      ushort ch = StringGetCharacter(s, i);
      if(ch == '"')
         out += "\\\"";
      else if(ch == '\\')
         out += "\\\\";
      else if(ch == 0x08)
         out += "\\b";
      else if(ch == 0x0C)
         out += "\\f";
      else if(ch == '\n')
         out += "\\n";
      else if(ch == '\r')
         out += "\\r";
      else if(ch == '\t')
         out += "\\t";
      else if(ch < 0x20)
         out += StringFormat("\\u%04x", (int)ch);
      else
         out += ShortToString(ch);
   }
   return "\"" + out + "\"";
}

string JsonDouble(const double v)
{
   if(!MathIsValidNumber(v))
      return "0";
   if(v == 0.0)
      return "0";
   string s = StringFormat("%.15g", v);
   if(StringFind(s, "nan") >= 0 || StringFind(s, "inf") >= 0 || StringFind(s, "IND") >= 0)
      return "0";
   return s;
}

string JsonBool(const bool v)
{
   return v ? "true" : "false";
}

//+------------------------------------------------------------------+
//| Minimal flat JSON parser (handles escaped strings, ints, arrays) |
//+------------------------------------------------------------------+
int JsonSkipWs(const string s, int pos)
{
   int n = StringLen(s);
   while(pos < n)
   {
      ushort c = StringGetCharacter(s, pos);
      if(c == ' ' || c == '\t' || c == '\r' || c == '\n')
         pos++;
      else
         break;
   }
   return pos;
}

int HexVal(const ushort ch)
{
   if(ch >= '0' && ch <= '9') return (int)(ch - '0');
   if(ch >= 'a' && ch <= 'f') return (int)(ch - 'a' + 10);
   if(ch >= 'A' && ch <= 'F') return (int)(ch - 'A' + 10);
   return -1;
}

bool JsonParseString(const string s, int &pos, string &out_val)
{
   out_val = "";
   int n = StringLen(s);
   pos = JsonSkipWs(s, pos);
   if(pos >= n || StringGetCharacter(s, pos) != '"')
      return false;
   pos++;
   while(pos < n)
   {
      ushort ch = StringGetCharacter(s, pos);
      pos++;
      if(ch == '"')
         return true;
      if(ch == '\\')
      {
         if(pos >= n)
            return false;
         ushort esc = StringGetCharacter(s, pos);
         pos++;
         if(esc == '"') out_val += "\"";
         else if(esc == '\\') out_val += "\\";
         else if(esc == '/') out_val += "/";
         else if(esc == 'b') out_val += ShortToString((ushort)0x08);
         else if(esc == 'f') out_val += ShortToString((ushort)0x0C);
         else if(esc == 'n') out_val += "\n";
         else if(esc == 'r') out_val += "\r";
         else if(esc == 't') out_val += "\t";
         else if(esc == 'u' && pos + 4 <= n)
         {
            int d0 = HexVal(StringGetCharacter(s, pos));
            int d1 = HexVal(StringGetCharacter(s, pos + 1));
            int d2 = HexVal(StringGetCharacter(s, pos + 2));
            int d3 = HexVal(StringGetCharacter(s, pos + 3));
            if(d0 >= 0 && d1 >= 0 && d2 >= 0 && d3 >= 0)
            {
               ushort code = (ushort)((d0 << 12) | (d1 << 8) | (d2 << 4) | d3);
               out_val += ShortToString(code);
               pos += 4;
            }
         }
         else
            out_val += ShortToString(esc);
      }
      else
      {
         out_val += ShortToString(ch);
      }
   }
   return false;
}

int JsonSkipValue(const string s, int pos)
{
   int n = StringLen(s);
   pos = JsonSkipWs(s, pos);
   if(pos >= n)
      return n;
   ushort ch = StringGetCharacter(s, pos);
   if(ch == '"')
   {
      string dummy = "";
      if(!JsonParseString(s, pos, dummy))
         return n;
      return pos;
   }
   if(ch == '{' || ch == '[')
   {
      ushort open_c  = ch;
      ushort close_c = (ch == '{') ? '}' : ']';
      int depth = 1;
      pos++;
      while(pos < n && depth > 0)
      {
         ushort c = StringGetCharacter(s, pos);
         if(c == '"')
         {
            string dummy = "";
            if(!JsonParseString(s, pos, dummy))
               return n;
            continue;
         }
         if(c == open_c) depth++;
         else if(c == close_c) depth--;
         pos++;
      }
      return pos;
   }
   while(pos < n)
   {
      ushort c = StringGetCharacter(s, pos);
      if(c == ',' || c == '}' || c == ']' || c == ' ' || c == '\t' || c == '\r' || c == '\n')
         break;
      pos++;
   }
   return pos;
}

bool JsonFindFieldValuePos(const string json, const string key_name, int &val_pos)
{
   int n = StringLen(json);
   int pos = JsonSkipWs(json, 0);
   if(pos >= n || StringGetCharacter(json, pos) != '{')
      return false;
   pos++;
   while(pos < n)
   {
      pos = JsonSkipWs(json, pos);
      if(pos >= n)
         return false;
      ushort c = StringGetCharacter(json, pos);
      if(c == '}')
         return false;
      if(c == ',')
      {
         pos++;
         continue;
      }
      string k = "";
      if(!JsonParseString(json, pos, k))
         return false;
      pos = JsonSkipWs(json, pos);
      if(pos >= n || StringGetCharacter(json, pos) != ':')
         return false;
      pos = JsonSkipWs(json, pos + 1);
      if(k == key_name)
      {
         val_pos = pos;
         return true;
      }
      pos = JsonSkipValue(json, pos);
   }
   return false;
}

bool JsonGetString(const string json, const string key_name, string &out_val)
{
   out_val = "";
   int pos = 0;
   if(!JsonFindFieldValuePos(json, key_name, pos))
      return false;
   return JsonParseString(json, pos, out_val);
}

bool JsonGetLong(const string json, const string key_name, long &out_val)
{
   out_val = 0;
   int pos = 0;
   if(!JsonFindFieldValuePos(json, key_name, pos))
      return false;
   int end_pos = JsonSkipValue(json, pos);
   if(end_pos <= pos)
      return false;
   string raw = StringSubstr(json, pos, end_pos - pos);
   StringTrimLeft(raw);
   StringTrimRight(raw);
   if(raw == "null" || StringLen(raw) == 0)
      return false;
   out_val = StringToInteger(raw);
   return true;
}

bool JsonGetStringArray(const string json, const string key_name, string &out_arr[])
{
   ArrayResize(out_arr, 0);
   int pos = 0;
   if(!JsonFindFieldValuePos(json, key_name, pos))
      return false;
   int n = StringLen(json);
   if(pos >= n || StringGetCharacter(json, pos) != '[')
      return false;
   pos++;
   while(pos < n)
   {
      pos = JsonSkipWs(json, pos);
      if(pos >= n)
         return false;
      ushort c = StringGetCharacter(json, pos);
      if(c == ']')
         return true;
      if(c == ',')
      {
         pos++;
         continue;
      }
      string item = "";
      if(!JsonParseString(json, pos, item))
         return false;
      int idx = ArraySize(out_arr);
      ArrayResize(out_arr, idx + 1);
      out_arr[idx] = item;
   }
   return false;
}

//+------------------------------------------------------------------+
//| Timeframe string -> ENUM_TIMEFRAMES                              |
//+------------------------------------------------------------------+
bool ParseTimeframe(const string tf_str, ENUM_TIMEFRAMES &out_tf)
{
   if(tf_str == "1m")  { out_tf = PERIOD_M1;  return true; }
   if(tf_str == "2m")  { out_tf = PERIOD_M2;  return true; }
   if(tf_str == "3m")  { out_tf = PERIOD_M3;  return true; }
   if(tf_str == "5m")  { out_tf = PERIOD_M5;  return true; }
   if(tf_str == "15m") { out_tf = PERIOD_M15; return true; }
   if(tf_str == "30m") { out_tf = PERIOD_M30; return true; }
   if(tf_str == "1h")  { out_tf = PERIOD_H1;  return true; }
   if(tf_str == "2h")  { out_tf = PERIOD_H2;  return true; }
   if(tf_str == "4h")  { out_tf = PERIOD_H4;  return true; }
   if(tf_str == "6h")  { out_tf = PERIOD_H6;  return true; }
   if(tf_str == "8h")  { out_tf = PERIOD_H8;  return true; }
   if(tf_str == "12h") { out_tf = PERIOD_H12; return true; }
   if(tf_str == "1d")  { out_tf = PERIOD_D1;  return true; }
   return false;
}

//+------------------------------------------------------------------+
//| Terminal & account JSON fragments                                |
//+------------------------------------------------------------------+
bool IsLoggedIn()
{
   long login = AccountInfoInteger(ACCOUNT_LOGIN);
   string server = AccountInfoString(ACCOUNT_SERVER);
   return (login != 0 || StringLen(server) > 0);
}

string BuildTerminalJson()
{
   string company      = TerminalInfoString(TERMINAL_COMPANY);
   string name         = TerminalInfoString(TERMINAL_NAME);
   if(StringLen(name) == 0)
      name = "MetaTrader 5";
   long   build        = TerminalInfoInteger(TERMINAL_BUILD);
   long   maxbars      = TerminalInfoInteger(TERMINAL_MAXBARS);
   if(maxbars <= 0)
      maxbars = 100000;
   bool   connected    = (TerminalInfoInteger(TERMINAL_CONNECTED) != 0);
   bool   tradeAllowed = (TerminalInfoInteger(TERMINAL_TRADE_ALLOWED) != 0);
   return StringFormat(
      "{\"company\":%s,\"name\":%s,\"build\":%I64d,\"maxbars\":%I64d,\"connected\":%s,\"tradeAllowed\":%s}",
      JsonEscape(company),
      JsonEscape(name),
      build,
      maxbars,
      JsonBool(connected),
      JsonBool(tradeAllowed)
   );
}

string BuildAccountJson()
{
   string server    = AccountInfoString(ACCOUNT_SERVER);
   long   login     = AccountInfoInteger(ACCOUNT_LOGIN);
   string currency  = AccountInfoString(ACCOUNT_CURRENCY);
   if(StringLen(currency) == 0)
      currency = "USD";
   long   leverage  = AccountInfoInteger(ACCOUNT_LEVERAGE);
   if(leverage <= 0)
      leverage = 1;
   string company   = AccountInfoString(ACCOUNT_COMPANY);
   long   tradeMode = AccountInfoInteger(ACCOUNT_TRADE_MODE);
   return StringFormat(
      "{\"server\":%s,\"login\":%I64d,\"currency\":%s,\"leverage\":%I64d,\"company\":%s,\"tradeMode\":%I64d}",
      JsonEscape(server),
      login,
      JsonEscape(currency),
      leverage,
      JsonEscape(company),
      tradeMode
   );
}

double SymbolPointOrDigits(const string symbol)
{
   double pt = SymbolInfoDouble(symbol, SYMBOL_POINT);
   if(pt > 0.0 && MathIsValidNumber(pt))
      return pt;
   long digits = SymbolInfoInteger(symbol, SYMBOL_DIGITS);
   if(digits > 0 && digits <= 12)
      return MathPow(10.0, -(double)digits);
   return 0.0;
}

//+------------------------------------------------------------------+
//| Heartbeat & root index.json maintenance                          |
//+------------------------------------------------------------------+
void WriteHeartbeat()
{
   long   ts_ms      = NowUtcMs();
   long   srv_sec    = (long)TimeCurrent();
   long   gmt_sec    = (long)TimeGMT();
   long   utc_offset = srv_sec - gmt_sec;
   string company    = TerminalInfoString(TERMINAL_COMPANY);
   string name       = TerminalInfoString(TERMINAL_NAME);
   if(StringLen(name) == 0)
      name = "MetaTrader 5";
   long   build      = TerminalInfoInteger(TERMINAL_BUILD);
   long   maxbars    = TerminalInfoInteger(TERMINAL_MAXBARS);
   if(maxbars <= 0)
      maxbars = 100000;
   bool   trade_ok   = (TerminalInfoInteger(TERMINAL_TRADE_ALLOWED) != 0);
   bool   connected  = (TerminalInfoInteger(TERMINAL_CONNECTED) != 0);
   string server     = AccountInfoString(ACCOUNT_SERVER);
   long   login      = AccountInfoInteger(ACCOUNT_LOGIN);
   string currency   = AccountInfoString(ACCOUNT_CURRENCY);
   if(StringLen(currency) == 0)
      currency = "USD";
   long   leverage   = AccountInfoInteger(ACCOUNT_LEVERAGE);
   if(leverage <= 0)
      leverage = 1;
   string acct_co    = AccountInfoString(ACCOUNT_COMPANY);
   long   trade_mode = AccountInfoInteger(ACCOUNT_TRADE_MODE);

   string body = "{";
   body += "\"protocolVersion\":" + IntegerToString(BRIDGE_PROTOCOL_VERSION) + ",";
   body += "\"instanceId\":" + JsonEscape(g_instance_id) + ",";
   body += "\"terminalHash\":" + JsonEscape(g_terminal_hash) + ",";
   body += "\"dataPath\":" + JsonEscape(g_data_path) + ",";
   body += "\"installPath\":" + JsonEscape(g_install_path) + ",";
   body += "\"commonPath\":" + JsonEscape(g_common_path) + ",";
   body += "\"company\":" + JsonEscape(company) + ",";
   body += "\"name\":" + JsonEscape(name) + ",";
   body += "\"build\":" + IntegerToString(build) + ",";
   body += "\"maxbars\":" + IntegerToString(maxbars) + ",";
   body += "\"server\":" + JsonEscape(server) + ",";
   body += "\"login\":" + IntegerToString(login) + ",";
   body += "\"currency\":" + JsonEscape(currency) + ",";
   body += "\"leverage\":" + IntegerToString(leverage) + ",";
   body += "\"accountCompany\":" + JsonEscape(acct_co) + ",";
   body += "\"tradeMode\":" + IntegerToString(trade_mode) + ",";
   body += "\"tradeAllowed\":" + JsonBool(trade_ok) + ",";
   body += "\"connected\":" + JsonBool(connected) + ",";
   body += "\"busy\":" + JsonBool(StringLen(g_busy_req_id) > 0) + ",";
   body += "\"busyOp\":" + JsonEscape(g_busy_op) + ",";
   body += "\"busyReqId\":" + JsonEscape(g_busy_req_id) + ",";
   body += "\"timestampMs\":" + IntegerToString(ts_ms) + ",";
   body += "\"serverTimeSec\":" + IntegerToString(srv_sec) + ",";
   body += "\"utcOffsetSeconds\":" + IntegerToString(utc_offset);
   body += "}";

   if(WriteUtf8Atomic(g_bridge_dir + "\\heartbeat.json", body, ".tmp"))
   {
      g_last_hb_tick   = GetTickCount64();
      g_hb_marked_busy = (StringLen(g_busy_req_id) > 0);
   }
}

void MaybeRefreshHeartbeat(const bool force = false)
{
   ulong now_tick = GetTickCount64();
   if(force || g_last_hb_tick == 0 || (now_tick >= g_last_hb_tick && now_tick - g_last_hb_tick >= HEARTBEAT_INTERVAL_MS))
      WriteHeartbeat();
}

void WriteIndex()
{
   long now_ms = NowUtcMs();
   string own_server = AccountInfoString(ACCOUNT_SERVER);
   long   own_login  = AccountInfoInteger(ACCOUNT_LOGIN);

   string body = "{\"protocolVersion\":" + IntegerToString(BRIDGE_PROTOCOL_VERSION) + ",\"terminals\":{";
   bool first = true;

   // Always include our own live entry first.
   body += JsonEscape(g_terminal_hash) + ":{";
   body += "\"dataPath\":" + JsonEscape(g_data_path) + ",";
   body += "\"installPath\":" + JsonEscape(g_install_path) + ",";
   body += "\"server\":" + JsonEscape(own_server) + ",";
   body += "\"login\":" + IntegerToString(own_login) + ",";
   body += "\"heartbeatAtMs\":" + IntegerToString(now_ms) + ",";
   body += "\"protocolVersion\":" + IntegerToString(BRIDGE_PROTOCOL_VERSION);
   body += "}";
   first = false;

   // Merge sibling terminal hashes by inspecting their heartbeat.json files (zero cross-overwrite).
   string found_name = "";
   long search = FileFindFirst(BRIDGE_ROOT_DIR + "\\*", found_name, FILE_COMMON);
   if(search != INVALID_HANDLE)
   {
      do
      {
         int flen = StringLen(found_name);
         if(flen < 2 || StringSubstr(found_name, flen - 1, 1) != "\\")
            continue;
         string sub = StringSubstr(found_name, 0, flen - 1);
         if(sub == g_terminal_hash || StringLen(sub) != 16)
            continue;
         string hb_text = "";
         if(!ReadUtf8Common(BRIDGE_ROOT_DIR + "\\" + sub + "\\heartbeat.json", hb_text))
            continue;
         string sib_data = "", sib_install = "", sib_server = "";
         long sib_ts = 0, sib_proto = 0, sib_login = 0;
         JsonGetString(hb_text, "dataPath", sib_data);
         JsonGetString(hb_text, "installPath", sib_install);
         JsonGetString(hb_text, "server", sib_server);
         JsonGetLong(hb_text, "login", sib_login);
         JsonGetLong(hb_text, "timestampMs", sib_ts);
         JsonGetLong(hb_text, "protocolVersion", sib_proto);
         if(!first)
            body += ",";
         first = false;
         body += JsonEscape(sub) + ":{";
         body += "\"dataPath\":" + JsonEscape(sib_data) + ",";
         body += "\"installPath\":" + JsonEscape(sib_install) + ",";
         body += "\"server\":" + JsonEscape(sib_server) + ",";
         body += "\"login\":" + IntegerToString(sib_login) + ",";
         body += "\"heartbeatAtMs\":" + IntegerToString(sib_ts) + ",";
         body += "\"protocolVersion\":" + IntegerToString(sib_proto);
         body += "}";
      }
      while(FileFindNext(search, found_name));
      FileFindClose(search);
   }

   body += "}}";
   WriteUtf8Atomic(BRIDGE_ROOT_DIR + "\\index.json", body, "." + g_terminal_hash + ".tmp");
}

//+------------------------------------------------------------------+
//| Stale temp / response file cleanup (> 60s old)                   |
//+------------------------------------------------------------------+
void CleanupFolderOlderThan(const string dir_rel, const string pattern, const long cutoff_local_sec)
{
   string fname = "";
   long h = FileFindFirst(dir_rel + "\\" + pattern, fname, FILE_COMMON);
   if(h == INVALID_HANDLE)
      return;
   string to_delete[];
   do
   {
      int flen = StringLen(fname);
      if(flen == 0 || StringSubstr(fname, flen - 1, 1) == "\\")
         continue;
      string full_rel = dir_rel + "\\" + fname;
      long mtime = FileGetInteger(full_rel, FILE_MODIFY_DATE, true);
      if(mtime > 0 && mtime < cutoff_local_sec)
      {
         int idx = ArraySize(to_delete);
         ArrayResize(to_delete, idx + 1);
         to_delete[idx] = full_rel;
      }
   }
   while(FileFindNext(h, fname));
   FileFindClose(h);

   int total = ArraySize(to_delete);
   for(int i = 0; i < total; i++)
      FileDelete(to_delete[i], FILE_COMMON);
}

void CleanupStaleFiles()
{
   long fs_now = FileGetInteger(g_bridge_dir + "\\heartbeat.json", FILE_MODIFY_DATE, true);
   if(fs_now <= 0)
      fs_now = MathMin((long)TimeLocal(), (long)TimeGMT());
   long cutoff = fs_now - STALE_FILE_AGE_SEC;
   CleanupFolderOlderThan(g_resp_dir, "*", cutoff);
   CleanupFolderOlderThan(g_req_dir, "*", cutoff);
   CleanupFolderOlderThan(g_bridge_dir, "*.tmp", cutoff);
}

//+------------------------------------------------------------------+
//| Binary v1 (TXB1) writers                                         |
//+------------------------------------------------------------------+
void InitTxB1Header(TxB1Header &hdr, const ushort kind, const ulong count)
{
   hdr.magic[0] = 'T';
   hdr.magic[1] = 'X';
   hdr.magic[2] = 'B';
   hdr.magic[3] = '1';
   hdr.kind     = kind;
   hdr.flags    = 0;
   hdr.count    = count;
}

bool WriteRatesBin(const string dst_rel, const MqlRates &rates[], const int count)
{
   string tmp_rel = dst_rel + ".tmp";
   int fh = FileOpen(tmp_rel, FILE_WRITE | FILE_BIN | FILE_COMMON);
   if(fh == INVALID_HANDLE)
      return false;
   TxB1Header hdr;
   InitTxB1Header(hdr, TXB1_KIND_RATES, (ulong)count);
   bool ok = (FileWriteStruct(fh, hdr) == sizeof(TxB1Header));
   TxRateRow batch[];
   int pos = 0;
   while(ok && pos < count && !IsStopped())
   {
      int chunk = MathMin(BIN_BATCH_ROWS, count - pos);
      ArrayResize(batch, chunk);
      for(int i = 0; i < chunk; i++)
      {
         if((i & 16383) == 16383)
         {
            MaybeRefreshHeartbeat();
            if(IsStopped())
            {
               ok = false;
               break;
            }
         }
         int src_i = pos + i;
         batch[i].time_sec    = (long)rates[src_i].time;
         batch[i].open        = rates[src_i].open;
         batch[i].high        = rates[src_i].high;
         batch[i].low         = rates[src_i].low;
         batch[i].close       = rates[src_i].close;
         batch[i].tick_volume = (double)rates[src_i].tick_volume;
         batch[i].real_volume = (double)rates[src_i].real_volume;
         batch[i].spread      = rates[src_i].spread;
         batch[i].pad         = 0;
      }
      if(ok && FileWriteArray(fh, batch, 0, chunk) != (uint)chunk)
         ok = false;
      pos += chunk;
      MaybeRefreshHeartbeat();
   }
   if(IsStopped())
      ok = false;
   FileClose(fh);
   if(!ok)
   {
      FileDelete(tmp_rel, FILE_COMMON);
      return false;
   }
   return AtomicMoveCommon(tmp_rel, dst_rel);
}

bool WriteQuoteTicksBin(const string dst_rel, const MqlTick &ticks[], const int count)
{
   string tmp_rel = dst_rel + ".tmp";
   int fh = FileOpen(tmp_rel, FILE_WRITE | FILE_BIN | FILE_COMMON);
   if(fh == INVALID_HANDLE)
      return false;
   TxB1Header hdr;
   InitTxB1Header(hdr, TXB1_KIND_TICKS_QUOTE, (ulong)count);
   bool ok = (FileWriteStruct(fh, hdr) == sizeof(TxB1Header));
   TxQuoteTickRow batch[];
   int pos = 0;
   while(ok && pos < count && !IsStopped())
   {
      int chunk = MathMin(BIN_BATCH_ROWS, count - pos);
      ArrayResize(batch, chunk);
      for(int i = 0; i < chunk; i++)
      {
         if((i & 16383) == 16383)
         {
            MaybeRefreshHeartbeat();
            if(IsStopped())
            {
               ok = false;
               break;
            }
         }
         int src_i = pos + i;
         long msc = ticks[src_i].time_msc;
         if(msc == 0 && ticks[src_i].time != 0)
            msc = (long)ticks[src_i].time * 1000;
         batch[i].time_msc = msc;
         batch[i].bid      = ticks[src_i].bid;
         batch[i].ask      = ticks[src_i].ask;
         batch[i].flags    = (int)ticks[src_i].flags;
         batch[i].pad      = 0;
      }
      if(ok && FileWriteArray(fh, batch, 0, chunk) != (uint)chunk)
         ok = false;
      pos += chunk;
      MaybeRefreshHeartbeat();
   }
   if(IsStopped())
      ok = false;
   FileClose(fh);
   if(!ok)
   {
      FileDelete(tmp_rel, FILE_COMMON);
      return false;
   }
   return AtomicMoveCommon(tmp_rel, dst_rel);
}

bool WriteTradeTicksBin(const string dst_rel, const MqlTick &ticks[], const int count)
{
   string tmp_rel = dst_rel + ".tmp";
   int fh = FileOpen(tmp_rel, FILE_WRITE | FILE_BIN | FILE_COMMON);
   if(fh == INVALID_HANDLE)
      return false;
   TxB1Header hdr;
   InitTxB1Header(hdr, TXB1_KIND_TICKS_TRADE, (ulong)count);
   bool ok = (FileWriteStruct(fh, hdr) == sizeof(TxB1Header));
   TxTradeTickRow batch[];
   int pos = 0;
   while(ok && pos < count && !IsStopped())
   {
      int chunk = MathMin(BIN_BATCH_ROWS, count - pos);
      ArrayResize(batch, chunk);
      for(int i = 0; i < chunk; i++)
      {
         if((i & 16383) == 16383)
         {
            MaybeRefreshHeartbeat();
            if(IsStopped())
            {
               ok = false;
               break;
            }
         }
         int src_i = pos + i;
         long msc = ticks[src_i].time_msc;
         if(msc == 0 && ticks[src_i].time != 0)
            msc = (long)ticks[src_i].time * 1000;
         double vol = (ticks[src_i].volume_real > 0.0) ? ticks[src_i].volume_real : (double)ticks[src_i].volume;
         batch[i].time_msc = msc;
         batch[i].last     = ticks[src_i].last;
         batch[i].volume   = vol;
         batch[i].flags    = (int)ticks[src_i].flags;
         batch[i].pad      = 0;
      }
      if(ok && FileWriteArray(fh, batch, 0, chunk) != (uint)chunk)
         ok = false;
      pos += chunk;
      MaybeRefreshHeartbeat();
   }
   if(IsStopped())
      ok = false;
   FileClose(fh);
   if(!ok)
   {
      FileDelete(tmp_rel, FILE_COMMON);
      return false;
   }
   return AtomicMoveCommon(tmp_rel, dst_rel);
}

//+------------------------------------------------------------------+
//| RPC response writers                                             |
//+------------------------------------------------------------------+
void SendErrorResponse(const string req_id, const string code, const string message)
{
   string body = "{";
   body += "\"id\":" + JsonEscape(req_id) + ",";
   body += "\"ok\":false,";
   body += "\"code\":" + JsonEscape(code) + ",";
   body += "\"message\":" + JsonEscape(message);
   body += "}";
   WriteUtf8Atomic(g_resp_dir + "\\" + req_id + ".json", body, ".tmp");
}

void HandleConnect(const string req_id)
{
   if(!IsLoggedIn())
   {
      SendErrorResponse(req_id, "source_unavailable", "mt5_not_logged_in");
      return;
   }
   string body = "{";
   body += "\"id\":" + JsonEscape(req_id) + ",";
   body += "\"ok\":true,";
   body += "\"result\":{";
   body += "\"protocolVersion\":" + IntegerToString(BRIDGE_PROTOCOL_VERSION) + ",";
   body += "\"terminalHash\":" + JsonEscape(g_terminal_hash) + ",";
   body += "\"terminal\":" + BuildTerminalJson() + ",";
   body += "\"account\":" + BuildAccountJson();
   body += "}}";
   WriteUtf8Atomic(g_resp_dir + "\\" + req_id + ".json", body, ".tmp");
}

void HandleSymbols(const string req_id)
{
   if(!IsLoggedIn())
   {
      SendErrorResponse(req_id, "source_unavailable", "mt5_not_logged_in");
      return;
   }
   string dst_rel = g_resp_dir + "\\" + req_id + ".json";
   string tmp_rel = dst_rel + ".tmp";
   int fh = FileOpen(tmp_rel, FILE_WRITE | FILE_BIN | FILE_COMMON);
   if(fh == INVALID_HANDLE)
   {
      SendErrorResponse(req_id, "source_unavailable", "bridge_write_failed");
      return;
   }

   bool ok = true;
   string head = "{\"id\":" + JsonEscape(req_id) + ",\"ok\":true,\"result\":{";
   head += "\"terminal\":" + BuildTerminalJson() + ",";
   head += "\"account\":" + BuildAccountJson() + ",";
   head += "\"symbols\":[";
   ok = WriteUtf8ToHandle(fh, head);

   int total = SymbolsTotal(false);
   bool first_sym = true;
   for(int i = 0; i < total && ok && !IsStopped(); i++)
   {
      if((i & 63) == 0)
         MaybeRefreshHeartbeat();
      string sym = SymbolName(i, false);
      if(StringLen(sym) == 0)
         continue;
      string path_str    = SymbolInfoString(sym, SYMBOL_PATH);
      string desc_str    = SymbolInfoString(sym, SYMBOL_DESCRIPTION);
      long   digits      = SymbolInfoInteger(sym, SYMBOL_DIGITS);
      double point       = SymbolInfoDouble(sym, SYMBOL_POINT);
      double contract_sz = SymbolInfoDouble(sym, SYMBOL_TRADE_CONTRACT_SIZE);
      if(contract_sz <= 0.0 || !MathIsValidNumber(contract_sz))
         contract_sz = 1.0;
      double tick_sz     = SymbolInfoDouble(sym, SYMBOL_TRADE_TICK_SIZE);
      if(tick_sz <= 0.0 || !MathIsValidNumber(tick_sz))
         tick_sz = point;
      double tick_val    = SymbolInfoDouble(sym, SYMBOL_TRADE_TICK_VALUE);
      double vol_min     = SymbolInfoDouble(sym, SYMBOL_VOLUME_MIN);
      if(vol_min <= 0.0 || !MathIsValidNumber(vol_min))
         vol_min = 0.01;
      double vol_step    = SymbolInfoDouble(sym, SYMBOL_VOLUME_STEP);
      if(vol_step <= 0.0 || !MathIsValidNumber(vol_step))
         vol_step = 0.01;
      double vol_max     = SymbolInfoDouble(sym, SYMBOL_VOLUME_MAX);
      if(vol_max <= 0.0 || !MathIsValidNumber(vol_max))
         vol_max = 100.0;
      string ccy_base    = SymbolInfoString(sym, SYMBOL_CURRENCY_BASE);
      string ccy_profit  = SymbolInfoString(sym, SYMBOL_CURRENCY_PROFIT);
      string ccy_margin  = SymbolInfoString(sym, SYMBOL_CURRENCY_MARGIN);
      long   calc_mode   = SymbolInfoInteger(sym, SYMBOL_TRADE_CALC_MODE);
      long   swap_mode   = SymbolInfoInteger(sym, SYMBOL_SWAP_MODE);
      double swap_long   = SymbolInfoDouble(sym, SYMBOL_SWAP_LONG);
      double swap_short  = SymbolInfoDouble(sym, SYMBOL_SWAP_SHORT);
      long   swap_r3     = SymbolInfoInteger(sym, SYMBOL_SWAP_ROLLOVER3DAYS);
      double m_init      = SymbolInfoDouble(sym, SYMBOL_MARGIN_INITIAL);
      double m_maint     = SymbolInfoDouble(sym, SYMBOL_MARGIN_MAINTENANCE);
      double m_hedged    = SymbolInfoDouble(sym, SYMBOL_MARGIN_HEDGED);
      long   spread      = SymbolInfoInteger(sym, SYMBOL_SPREAD);
      bool   spread_flt  = (SymbolInfoInteger(sym, SYMBOL_SPREAD_FLOAT) != 0);
      long   stops_lvl   = SymbolInfoInteger(sym, SYMBOL_TRADE_STOPS_LEVEL);
      long   chart_mode  = SymbolInfoInteger(sym, SYMBOL_CHART_MODE);
      long   trade_mode  = SymbolInfoInteger(sym, SYMBOL_TRADE_MODE);
      bool   visible     = (SymbolInfoInteger(sym, SYMBOL_VISIBLE) != 0);

      string item = (first_sym ? "" : ",");
      first_sym = false;
      item += "{";
      item += "\"name\":" + JsonEscape(sym) + ",";
      item += "\"path\":" + JsonEscape(path_str) + ",";
      item += "\"description\":" + JsonEscape(desc_str) + ",";
      item += "\"digits\":" + IntegerToString(digits) + ",";
      item += "\"point\":" + JsonDouble(point) + ",";
      item += "\"contractSize\":" + JsonDouble(contract_sz) + ",";
      item += "\"tickSize\":" + JsonDouble(tick_sz) + ",";
      item += "\"tickValue\":" + JsonDouble(tick_val) + ",";
      item += "\"volumeMin\":" + JsonDouble(vol_min) + ",";
      item += "\"volumeStep\":" + JsonDouble(vol_step) + ",";
      item += "\"volumeMax\":" + JsonDouble(vol_max) + ",";
      item += "\"currencyBase\":" + JsonEscape(ccy_base) + ",";
      item += "\"currencyProfit\":" + JsonEscape(ccy_profit) + ",";
      item += "\"currencyMargin\":" + JsonEscape(ccy_margin) + ",";
      item += "\"calcMode\":" + IntegerToString(calc_mode) + ",";
      item += "\"swapMode\":" + IntegerToString(swap_mode) + ",";
      item += "\"swapLong\":" + JsonDouble(swap_long) + ",";
      item += "\"swapShort\":" + JsonDouble(swap_short) + ",";
      item += "\"swapRollover3Days\":" + IntegerToString(swap_r3) + ",";
      item += "\"marginInitial\":" + JsonDouble(m_init) + ",";
      item += "\"marginMaintenance\":" + JsonDouble(m_maint) + ",";
      item += "\"marginHedged\":" + JsonDouble(m_hedged) + ",";
      item += "\"spread\":" + IntegerToString(spread) + ",";
      item += "\"spreadFloat\":" + JsonBool(spread_flt) + ",";
      item += "\"stopsLevel\":" + IntegerToString(stops_lvl) + ",";
      item += "\"chartMode\":" + IntegerToString(chart_mode) + ",";
      item += "\"tradeMode\":" + IntegerToString(trade_mode) + ",";
      item += "\"visible\":" + JsonBool(visible);
      item += "}";
      ok = WriteUtf8ToHandle(fh, item);
   }

   if(IsStopped())
      ok = false;
   if(ok)
      ok = WriteUtf8ToHandle(fh, "]}}");
   FileClose(fh);
   if(!ok)
   {
      FileDelete(tmp_rel, FILE_COMMON);
      if(!IsStopped())
         SendErrorResponse(req_id, "source_unavailable", "bridge_write_failed");
      return;
   }
   AtomicMoveCommon(tmp_rel, dst_rel);
}

void HandleRatesRange(const string req_id, const string req_json)
{
   if(!IsLoggedIn())
   {
      SendErrorResponse(req_id, "source_unavailable", "mt5_not_logged_in");
      return;
   }
   string symbol = "", tf_str = "";
   long start_sec = 0, end_sec = 0;
   if(!JsonGetString(req_json, "symbol", symbol) || !JsonGetString(req_json, "timeframe", tf_str))
   {
      SendErrorResponse(req_id, "invalid_input", "missing_symbol_or_timeframe");
      return;
   }
   JsonGetLong(req_json, "start", start_sec);
   JsonGetLong(req_json, "end", end_sec);
   if(start_sec < 0) start_sec = 0;
   if(end_sec < 0)   end_sec = 0;

   ENUM_TIMEFRAMES tf = PERIOD_M1;
   if(!ParseTimeframe(tf_str, tf))
   {
      SendErrorResponse(req_id, "unsupported", "unsupported_timeframe:" + tf_str);
      return;
   }
   SymbolSelect(symbol, true);
   double point = SymbolPointOrDigits(symbol);
   MqlRates rates[];
   ArraySetAsSeries(rates, false);
   int copied = CopyRates(symbol, tf, (datetime)start_sec, (datetime)end_sec, rates);
   MaybeRefreshHeartbeat();
   if(copied < 0)
      copied = 0;

   string bin_name = req_id + ".bin";
   if(!WriteRatesBin(g_resp_dir + "\\" + bin_name, rates, copied))
   {
      SendErrorResponse(req_id, "source_unavailable", "bridge_write_failed");
      return;
   }

   string body = "{";
   body += "\"id\":" + JsonEscape(req_id) + ",";
   body += "\"ok\":true,";
   body += "\"binFile\":" + JsonEscape(bin_name) + ",";
   body += "\"kind\":" + IntegerToString(TXB1_KIND_RATES) + ",";
   body += "\"count\":" + IntegerToString(copied) + ",";
   body += "\"point\":" + JsonDouble(point);
   body += "}";
   WriteUtf8Atomic(g_resp_dir + "\\" + req_id + ".json", body, ".tmp");
}

void HandleRatesLast(const string req_id, const string req_json)
{
   if(!IsLoggedIn())
   {
      SendErrorResponse(req_id, "source_unavailable", "mt5_not_logged_in");
      return;
   }
   string symbol = "", tf_str = "";
   long count = 2;
   if(!JsonGetString(req_json, "symbol", symbol) || !JsonGetString(req_json, "timeframe", tf_str))
   {
      SendErrorResponse(req_id, "invalid_input", "missing_symbol_or_timeframe");
      return;
   }
   JsonGetLong(req_json, "count", count);
   if(count < 1) count = 1;
   if(count > 10000) count = 10000;

   ENUM_TIMEFRAMES tf = PERIOD_M1;
   if(!ParseTimeframe(tf_str, tf))
   {
      SendErrorResponse(req_id, "unsupported", "unsupported_timeframe:" + tf_str);
      return;
   }
   bool connected = (TerminalInfoInteger(TERMINAL_CONNECTED) != 0);
   SymbolSelect(symbol, true);
   double point = SymbolPointOrDigits(symbol);
   MqlRates rates[];
   ArraySetAsSeries(rates, false);
   int copied = CopyRates(symbol, tf, 0, (int)count, rates);
   MaybeRefreshHeartbeat();
   if(copied < 0)
      copied = 0;

   string bin_name = req_id + ".bin";
   if(!WriteRatesBin(g_resp_dir + "\\" + bin_name, rates, copied))
   {
      SendErrorResponse(req_id, "source_unavailable", "bridge_write_failed");
      return;
   }

   string body = "{";
   body += "\"id\":" + JsonEscape(req_id) + ",";
   body += "\"ok\":true,";
   body += "\"binFile\":" + JsonEscape(bin_name) + ",";
   body += "\"kind\":" + IntegerToString(TXB1_KIND_RATES) + ",";
   body += "\"count\":" + IntegerToString(copied) + ",";
   body += "\"point\":" + JsonDouble(point) + ",";
   body += "\"connected\":" + JsonBool(connected);
   body += "}";
   WriteUtf8Atomic(g_resp_dir + "\\" + req_id + ".json", body, ".tmp");
}

void HandleTicksRange(const string req_id, const string req_json)
{
   if(!IsLoggedIn())
   {
      SendErrorResponse(req_id, "source_unavailable", "mt5_not_logged_in");
      return;
   }
   string symbol = "";
   long start_sec = 0, end_sec = 0;
   if(!JsonGetString(req_json, "symbol", symbol))
   {
      SendErrorResponse(req_id, "invalid_input", "missing_symbol");
      return;
   }
   JsonGetLong(req_json, "start", start_sec);
   JsonGetLong(req_json, "end", end_sec);
   if(start_sec < 0) start_sec = 0;
   if(end_sec < 0)   end_sec = 0;

   SymbolSelect(symbol, true);
   MqlTick ticks[];
   ArraySetAsSeries(ticks, false);
   int copied = CopyTicksRange(symbol, ticks, COPY_TICKS_ALL, (ulong)start_sec * 1000, (ulong)end_sec * 1000);
   MaybeRefreshHeartbeat();
   if(copied < 0)
      copied = 0;

   string bin_name = req_id + ".bin";
   if(!WriteQuoteTicksBin(g_resp_dir + "\\" + bin_name, ticks, copied))
   {
      SendErrorResponse(req_id, "source_unavailable", "bridge_write_failed");
      return;
   }

   string body = "{";
   body += "\"id\":" + JsonEscape(req_id) + ",";
   body += "\"ok\":true,";
   body += "\"binFile\":" + JsonEscape(bin_name) + ",";
   body += "\"kind\":" + IntegerToString(TXB1_KIND_TICKS_QUOTE) + ",";
   body += "\"count\":" + IntegerToString(copied);
   body += "}";
   WriteUtf8Atomic(g_resp_dir + "\\" + req_id + ".json", body, ".tmp");
}

void HandleTradesRange(const string req_id, const string req_json)
{
   if(!IsLoggedIn())
   {
      SendErrorResponse(req_id, "source_unavailable", "mt5_not_logged_in");
      return;
   }
   string symbol = "";
   long start_sec = 0, end_sec = 0;
   if(!JsonGetString(req_json, "symbol", symbol))
   {
      SendErrorResponse(req_id, "invalid_input", "missing_symbol");
      return;
   }
   JsonGetLong(req_json, "start", start_sec);
   JsonGetLong(req_json, "end", end_sec);
   if(start_sec < 0) start_sec = 0;
   if(end_sec < 0)   end_sec = 0;

   SymbolSelect(symbol, true);
   MqlTick ticks[];
   ArraySetAsSeries(ticks, false);
   int copied = CopyTicksRange(symbol, ticks, COPY_TICKS_TRADE, (ulong)start_sec * 1000, (ulong)end_sec * 1000);
   MaybeRefreshHeartbeat();
   if(copied < 0)
      copied = 0;

   string bin_name = req_id + ".bin";
   if(!WriteTradeTicksBin(g_resp_dir + "\\" + bin_name, ticks, copied))
   {
      SendErrorResponse(req_id, "source_unavailable", "bridge_write_failed");
      return;
   }

   string body = "{";
   body += "\"id\":" + JsonEscape(req_id) + ",";
   body += "\"ok\":true,";
   body += "\"binFile\":" + JsonEscape(bin_name) + ",";
   body += "\"kind\":" + IntegerToString(TXB1_KIND_TICKS_TRADE) + ",";
   body += "\"count\":" + IntegerToString(copied);
   body += "}";
   WriteUtf8Atomic(g_resp_dir + "\\" + req_id + ".json", body, ".tmp");
}

void HandleTicksFrom(const string req_id, const string req_json)
{
   if(!IsLoggedIn())
   {
      SendErrorResponse(req_id, "source_unavailable", "mt5_not_logged_in");
      return;
   }
   string symbol = "";
   long from_msc = 0, count = 5000;
   string mode = "trade";
   if(!JsonGetString(req_json, "symbol", symbol))
   {
      SendErrorResponse(req_id, "invalid_input", "missing_symbol");
      return;
   }
   JsonGetLong(req_json, "from_msc", from_msc);
   JsonGetLong(req_json, "count", count);
   JsonGetString(req_json, "mode", mode);
   if(from_msc < 0) from_msc = 0;
   if(count < 1) count = 1;
   if(count > 100000) count = 100000;

   bool connected = (TerminalInfoInteger(TERMINAL_CONNECTED) != 0);
   SymbolSelect(symbol, true);
   MqlTick ticks[];
   ArraySetAsSeries(ticks, false);
   bool quote_mode = (mode == "quote");
   uint copy_flags = quote_mode ? COPY_TICKS_ALL : COPY_TICKS_TRADE;
   int copied = CopyTicks(symbol, ticks, copy_flags, (ulong)from_msc, (uint)count);
   MaybeRefreshHeartbeat();
   if(copied < 0)
      copied = 0;

   string bin_name = req_id + ".bin";
   int kind = quote_mode ? TXB1_KIND_TICKS_QUOTE : TXB1_KIND_TICKS_TRADE;
   bool wrote = quote_mode
      ? WriteQuoteTicksBin(g_resp_dir + "\\" + bin_name, ticks, copied)
      : WriteTradeTicksBin(g_resp_dir + "\\" + bin_name, ticks, copied);
   if(!wrote)
   {
      SendErrorResponse(req_id, "source_unavailable", "bridge_write_failed");
      return;
   }

   string body = "{";
   body += "\"id\":" + JsonEscape(req_id) + ",";
   body += "\"ok\":true,";
   body += "\"binFile\":" + JsonEscape(bin_name) + ",";
   body += "\"kind\":" + IntegerToString(kind) + ",";
   body += "\"count\":" + IntegerToString(copied) + ",";
   body += "\"connected\":" + JsonBool(connected);
   body += "}";
   WriteUtf8Atomic(g_resp_dir + "\\" + req_id + ".json", body, ".tmp");
}

void HandleTicksLast(const string req_id, const string req_json)
{
   if(!IsLoggedIn())
   {
      SendErrorResponse(req_id, "source_unavailable", "mt5_not_logged_in");
      return;
   }
   string syms[];
   JsonGetStringArray(req_json, "symbols", syms);
   int n = ArraySize(syms);
   bool connected = (TerminalInfoInteger(TERMINAL_CONNECTED) != 0);

   MqlTick ticks[];
   ArrayResize(ticks, n);
   bool present[];
   ArrayResize(present, n);
   for(int i = 0; i < n; i++)
   {
      if((i & 63) == 0)
         MaybeRefreshHeartbeat();
      ZeroMemory(ticks[i]);
      SymbolSelect(syms[i], true);
      present[i] = SymbolInfoTick(syms[i], ticks[i]);
   }

   string bin_name = req_id + ".bin";
   if(!WriteQuoteTicksBin(g_resp_dir + "\\" + bin_name, ticks, n))
   {
      SendErrorResponse(req_id, "source_unavailable", "bridge_write_failed");
      return;
   }

   string syms_json = "[", present_json = "[", last_json = "[", vol_json = "[";
   for(int i = 0; i < n; i++)
   {
      if((i & 63) == 0)
         MaybeRefreshHeartbeat();
      if(i > 0)
      {
         syms_json    += ",";
         present_json += ",";
         last_json    += ",";
         vol_json     += ",";
      }
      syms_json    += JsonEscape(syms[i]);
      present_json += JsonBool(present[i]);
      double vol = (ticks[i].volume_real > 0.0) ? ticks[i].volume_real : (double)ticks[i].volume;
      last_json    += JsonDouble(present[i] ? ticks[i].last : 0.0);
      vol_json     += JsonDouble(present[i] ? vol : 0.0);
   }
   syms_json    += "]";
   present_json += "]";
   last_json    += "]";
   vol_json     += "]";

   string body = "{";
   body += "\"id\":" + JsonEscape(req_id) + ",";
   body += "\"ok\":true,";
   body += "\"binFile\":" + JsonEscape(bin_name) + ",";
   body += "\"kind\":" + IntegerToString(TXB1_KIND_TICKS_QUOTE) + ",";
   body += "\"count\":" + IntegerToString(n) + ",";
   body += "\"symbols\":" + syms_json + ",";
   body += "\"present\":" + present_json + ",";
   body += "\"last\":" + last_json + ",";
   body += "\"volume\":" + vol_json + ",";
   body += "\"connected\":" + JsonBool(connected);
   body += "}";
   WriteUtf8Atomic(g_resp_dir + "\\" + req_id + ".json", body, ".tmp");
}

//+------------------------------------------------------------------+
//| Live quotes subscription (live_sub.json 10s TTL -> live_ticks)   |
//+------------------------------------------------------------------+
void ResetLiveSubscription()
{
   g_live_seq        = -1;
   g_live_expires_ms = 0;
   g_live_session_id = "";
   g_live_last_conn  = false;
   ArrayResize(g_live_symbols, 0);
   ArrayResize(g_live_last_msc, 0);
   FileDelete(g_bridge_dir + "\\live_ticks.json", FILE_COMMON);
   FileDelete(g_bridge_dir + "\\live_ticks.bin", FILE_COMMON);
}

void PollLiveSubscription()
{
   string sub_rel = g_bridge_dir + "\\live_sub.json";
   if(!FileIsExist(sub_rel, FILE_COMMON))
      return;

   long now_ms = NowUtcMs();
   string sub_text = "";
   if(!ReadUtf8Common(sub_rel, sub_text))
      return;

   string cur_server = AccountInfoString(ACCOUNT_SERVER);
   long   cur_login  = AccountInfoInteger(ACCOUNT_LOGIN);
   string sub_server = "";
   long   sub_login  = 0;
   if(JsonGetString(sub_text, "server", sub_server) && StringLen(sub_server) > 0 && sub_server != cur_server)
      return;
   if(JsonGetLong(sub_text, "login", sub_login) && sub_login > 0 && sub_login != cur_login)
      return;

   long exp_ms = 0;
   long updated_ms = 0;
   long ttl_ms = 10000;
   long seq = 0;
   string session_id = "";
   JsonGetLong(sub_text, "expiresAtMs", exp_ms);
   JsonGetLong(sub_text, "updatedAtMs", updated_ms);
   JsonGetLong(sub_text, "ttlMs", ttl_ms);
   JsonGetLong(sub_text, "seq", seq);
   JsonGetString(sub_text, "sessionId", session_id);
   if(exp_ms <= 0 && updated_ms > 0)
      exp_ms = updated_ms + (ttl_ms > 0 ? ttl_ms : 10000);
   g_live_expires_ms = exp_ms;

   string new_syms[];
   JsonGetStringArray(sub_text, "symbols", new_syms);
   int new_n = ArraySize(new_syms);
   bool list_diff = (new_n != ArraySize(g_live_symbols));
   if(!list_diff)
   {
      for(int i = 0; i < new_n; i++)
      {
         if(new_syms[i] != g_live_symbols[i])
         {
            list_diff = true;
            break;
         }
      }
   }
   bool sub_changed = (session_id != g_live_session_id || seq != g_live_seq || list_diff);
   if(sub_changed)
   {
      g_live_session_id = session_id;
      g_live_seq = seq;
      ArrayResize(g_live_symbols, new_n);
      if(new_n > 0)
         ArrayCopy(g_live_symbols, new_syms);
      ArrayResize(g_live_last_msc, new_n);
      for(int i = 0; i < new_n; i++)
         g_live_last_msc[i] = -1;
      if(new_n == 0)
      {
         FileDelete(g_bridge_dir + "\\live_ticks.json", FILE_COMMON);
         FileDelete(g_bridge_dir + "\\live_ticks.bin", FILE_COMMON);
         return;
      }
   }

   if(now_ms > g_live_expires_ms)
      return;
   int n = ArraySize(g_live_symbols);
   if(n <= 0)
      return;

   bool connected = (TerminalInfoInteger(TERMINAL_CONNECTED) != 0);
   MqlTick ticks[];
   ArrayResize(ticks, n);
   bool present[];
   ArrayResize(present, n);
   long new_msc[];
   ArrayResize(new_msc, n);
   bool changed = sub_changed || (connected != g_live_last_conn);

   for(int i = 0; i < n; i++)
   {
      ZeroMemory(ticks[i]);
      SymbolSelect(g_live_symbols[i], true);
      present[i] = SymbolInfoTick(g_live_symbols[i], ticks[i]);
      long msc = present[i]
         ? (ticks[i].time_msc != 0 ? ticks[i].time_msc : (long)ticks[i].time * 1000)
         : 0;
      new_msc[i] = msc;
      if(msc != g_live_last_msc[i])
         changed = true;
   }

   if(!changed)
      return; // Zero empty writes when no subscribed symbol's time_msc, connected state, or subscription changed!

   if(!WriteQuoteTicksBin(g_bridge_dir + "\\live_ticks.bin", ticks, n))
      return;

   string syms_json = "[", present_json = "[", last_json = "[", vol_json = "[";
   for(int i = 0; i < n; i++)
   {
      if(i > 0)
      {
         syms_json    += ",";
         present_json += ",";
         last_json    += ",";
         vol_json     += ",";
      }
      syms_json    += JsonEscape(g_live_symbols[i]);
      present_json += JsonBool(present[i]);
      double vol = (ticks[i].volume_real > 0.0) ? ticks[i].volume_real : (double)ticks[i].volume;
      last_json    += JsonDouble(present[i] ? ticks[i].last : 0.0);
      vol_json     += JsonDouble(present[i] ? vol : 0.0);
   }
   syms_json    += "]";
   present_json += "]";
   last_json    += "]";
   vol_json     += "]";

   string meta = "{";
   meta += "\"protocolVersion\":" + IntegerToString(BRIDGE_PROTOCOL_VERSION) + ",";
   meta += "\"instanceId\":" + JsonEscape(g_instance_id) + ",";
   meta += "\"sessionId\":" + JsonEscape(g_live_session_id) + ",";
   meta += "\"server\":" + JsonEscape(cur_server) + ",";
   meta += "\"login\":" + IntegerToString(cur_login) + ",";
   meta += "\"seq\":" + IntegerToString(g_live_seq) + ",";
   meta += "\"updatedAtMs\":" + IntegerToString(now_ms) + ",";
   meta += "\"connected\":" + JsonBool(connected) + ",";
   meta += "\"symbols\":" + syms_json + ",";
   meta += "\"present\":" + present_json + ",";
   meta += "\"last\":" + last_json + ",";
   meta += "\"volume\":" + vol_json;
   meta += "}";
   if(WriteUtf8Atomic(g_bridge_dir + "\\live_ticks.json", meta, ".tmp"))
   {
      g_live_last_conn = connected;
      ArrayCopy(g_live_last_msc, new_msc);
   }
}

//+------------------------------------------------------------------+
//| Request queue scan & dispatch                                    |
//+------------------------------------------------------------------+
bool IsSafeBasename(const string name)
{
   int n = StringLen(name);
   if(n == 0 || n > 64)
      return false;
   if(StringFind(name, "..") >= 0)
      return false;
   for(int i = 0; i < n; i++)
   {
      ushort c = StringGetCharacter(name, i);
      if(c == '\\' || c == '/' || c == ':' || c < 0x20)
         return false;
   }
   return true;
}

bool ProcessOneRequestFile(const string fname)
{
   string req_rel = g_req_dir + "\\" + fname;
   string req_json = "";
   if(!ReadUtf8Common(req_rel, req_json))
      return false; // Transient open/read error: retry on next tick; CleanupStaleFiles removes >60s orphans.
   FileDelete(req_rel, FILE_COMMON);
   if(StringLen(req_json) == 0)
      return false;

   string req_id = "", op = "";
   if(!JsonGetString(req_json, "id", req_id) || !IsSafeBasename(req_id))
      return false;
   if(!JsonGetString(req_json, "op", op))
   {
      SendErrorResponse(req_id, "invalid_input", "missing_op");
      return true;
   }

   g_busy_req_id = req_id;
   g_busy_op     = op;
   bool heavy_op = (op == "symbols" || op == "rates_range" || op == "ticks_range" || op == "trades_range" || op == "ticks_from");
   if(heavy_op)
      WriteHeartbeat();
   else
      MaybeRefreshHeartbeat();

   if(op == "connect")           HandleConnect(req_id);
   else if(op == "symbols")      HandleSymbols(req_id);
   else if(op == "rates_range")  HandleRatesRange(req_id, req_json);
   else if(op == "rates_last")   HandleRatesLast(req_id, req_json);
   else if(op == "ticks_range")  HandleTicksRange(req_id, req_json);
   else if(op == "trades_range") HandleTradesRange(req_id, req_json);
   else if(op == "ticks_from")   HandleTicksFrom(req_id, req_json);
   else if(op == "ticks_last")   HandleTicksLast(req_id, req_json);
   else                          SendErrorResponse(req_id, "invalid_input", "unknown_op:" + op);

   g_busy_req_id = "";
   g_busy_op     = "";
   if(g_hb_marked_busy)
      WriteHeartbeat();
   else
      MaybeRefreshHeartbeat();

   return true;
}

bool ProcessPendingRequests()
{
   string fname = "";
   long h = FileFindFirst(g_req_dir + "\\*.json", fname, FILE_COMMON);
   if(h == INVALID_HANDLE)
      return false;

   string high_prio[];
   string norm_prio[];
   do
   {
      int flen = StringLen(fname);
      if(flen < 6 || StringSubstr(fname, flen - 5, 5) != ".json")
         continue;
      if(StringSubstr(fname, 0, 2) == "0_")
      {
         int idx = ArraySize(high_prio);
         ArrayResize(high_prio, idx + 1);
         high_prio[idx] = fname;
      }
      else
      {
         int idx = ArraySize(norm_prio);
         ArrayResize(norm_prio, idx + 1);
         norm_prio[idx] = fname;
      }
   }
   while(FileFindNext(h, fname));
   FileFindClose(h);

   bool did_work = false;
   int hi_n = ArraySize(high_prio);
   for(int i = 0; i < hi_n && !IsStopped(); i++)
   {
      MaybeRefreshHeartbeat();
      if(ProcessOneRequestFile(high_prio[i]))
         did_work = true;
      MaybeRefreshHeartbeat();
   }
   int lo_n = ArraySize(norm_prio);
   for(int i = 0; i < lo_n && !IsStopped(); i++)
   {
      MaybeRefreshHeartbeat();
      if(ProcessOneRequestFile(norm_prio[i]))
         did_work = true;
      MaybeRefreshHeartbeat();
      // After finishing a heavy request, immediately check for newly arrived live polls.
      if(i + 1 < lo_n)
         PollLiveSubscription();
   }
   return did_work;
}

//+------------------------------------------------------------------+
//| Service entry point                                              |
//+------------------------------------------------------------------+
void OnStart()
{
   g_data_path     = TerminalInfoString(TERMINAL_DATA_PATH);
   g_install_path  = TerminalInfoString(TERMINAL_PATH);
   g_common_path   = TerminalInfoString(TERMINAL_COMMONDATA_PATH);
   g_terminal_hash = ComputeTerminalHash(g_data_path);
   g_bridge_dir    = BRIDGE_ROOT_DIR + "\\" + g_terminal_hash;
   g_req_dir       = g_bridge_dir + "\\req";
   g_resp_dir      = g_bridge_dir + "\\resp";
   MathSrand((uint)(GetTickCount64() ^ (ulong)TimeLocal()));
   g_instance_id   = StringFormat("%I64x-%I64x-%04x", (ulong)NowUtcMs(), GetTickCount64(), MathRand());
   g_busy_req_id   = "";
   g_busy_op       = "";
   g_last_hb_tick  = 0;
   g_hb_marked_busy = false;

   FolderCreate(BRIDGE_ROOT_DIR, FILE_COMMON);
   FolderCreate(g_bridge_dir, FILE_COMMON);
   FolderCreate(g_req_dir, FILE_COMMON);
   FolderCreate(g_resp_dir, FILE_COMMON);

   WriteHeartbeat();
   WriteIndex();
   CleanupStaleFiles();

   g_last_server    = AccountInfoString(ACCOUNT_SERVER);
   g_last_login     = AccountInfoInteger(ACCOUNT_LOGIN);
   g_last_connected = (TerminalInfoInteger(TERMINAL_CONNECTED) != 0);

   PrintFormat(
      "TALYXBridge v%d started (hash=%s, server=%s, login=%I64d, structs=%d/%d/%d/%d)",
      BRIDGE_PROTOCOL_VERSION,
      g_terminal_hash,
      g_last_server,
      g_last_login,
      sizeof(TxB1Header),
      sizeof(TxRateRow),
      sizeof(TxQuoteTickRow),
      sizeof(TxTradeTickRow)
   );

   ulong last_index_tick   = GetTickCount64();
   ulong last_live_tick    = last_index_tick;
   ulong last_cleanup_tick = last_index_tick;

   while(!IsStopped())
   {
      bool did_work = ProcessPendingRequests();
      ulong now_tick = GetTickCount64();

      string cur_server = AccountInfoString(ACCOUNT_SERVER);
      long   cur_login  = AccountInfoInteger(ACCOUNT_LOGIN);
      bool   cur_conn   = (TerminalInfoInteger(TERMINAL_CONNECTED) != 0);
      bool   acct_changed  = (cur_server != g_last_server || cur_login != g_last_login);
      bool   state_changed = (acct_changed || cur_conn != g_last_connected);

      if(acct_changed)
         ResetLiveSubscription();

      if(state_changed || g_last_hb_tick == 0 || (now_tick >= g_last_hb_tick && now_tick - g_last_hb_tick >= HEARTBEAT_INTERVAL_MS))
      {
         g_last_server    = cur_server;
         g_last_login     = cur_login;
         g_last_connected = cur_conn;
         WriteHeartbeat();
      }

      if(state_changed || now_tick - last_index_tick >= INDEX_INTERVAL_MS)
      {
         WriteIndex();
         last_index_tick = now_tick;
      }

      if(now_tick - last_live_tick >= LIVE_POLL_INTERVAL_MS)
      {
         PollLiveSubscription();
         last_live_tick = now_tick;
      }

      if((did_work && now_tick - last_cleanup_tick >= 1000) || now_tick - last_cleanup_tick >= CLEANUP_INTERVAL_MS)
      {
         CleanupStaleFiles();
         last_cleanup_tick = now_tick;
      }

      if(!did_work)
         Sleep(IDLE_SLEEP_MS);
   }

   g_busy_req_id = "";
   g_busy_op     = "";
   FileDelete(g_bridge_dir + "\\heartbeat.json", FILE_COMMON);
   FileDelete(g_bridge_dir + "\\live_ticks.json", FILE_COMMON);
   FileDelete(g_bridge_dir + "\\live_ticks.bin", FILE_COMMON);
   Print("TALYXBridge stopped.");
}
//+------------------------------------------------------------------+
