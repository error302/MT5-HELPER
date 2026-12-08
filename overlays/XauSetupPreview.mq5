// Read-only indicator: draws an experimental watch, never a broker order.
#property copyright "XAUUSD research"
#property version "2.22"
#property indicator_chart_window
#property indicator_plots 0
#property indicator_buffers 0

input string PacketFile="XauSetupPreview\\preview.csv";
input bool UseMobileColors=true;
string Prefix="XAUPREVIEW_";
const color UpColor=C'38,194,129';
const color DownColor=C'239,83,80';
const color EntryColor=C'100,181,246';
const color GapColor=C'171,139,255';

void StyleChart()
{
   if(UseMobileColors)
   {
      ChartSetInteger(0,CHART_MODE,CHART_CANDLES);
      ChartSetInteger(0,CHART_COLOR_CANDLE_BULL,UpColor);
      ChartSetInteger(0,CHART_COLOR_CHART_UP,UpColor);
      ChartSetInteger(0,CHART_COLOR_CANDLE_BEAR,DownColor);
      ChartSetInteger(0,CHART_COLOR_CHART_DOWN,DownColor);
   }
   ChartSetInteger(0,CHART_AUTOSCROLL,true);
   ChartSetInteger(0,CHART_SHIFT,true);
   ChartSetInteger(0,CHART_SHOW_TRADE_LEVELS,true);
   ChartSetInteger(0,CHART_SHOW_TRADE_HISTORY,true);
}

void Label(const string name,const string text,const int y,const color colour)
{
   string key=Prefix+name;
   if(text=="")
   {
      ObjectDelete(0,key);
      return;
   }
   if(ObjectFind(0,key)<0) ObjectCreate(0,key,OBJ_LABEL,0,0,0);
   ObjectSetInteger(0,key,OBJPROP_CORNER,CORNER_LEFT_UPPER);
   ObjectSetInteger(0,key,OBJPROP_XDISTANCE,18);
   ObjectSetInteger(0,key,OBJPROP_YDISTANCE,y);
   ObjectSetInteger(0,key,OBJPROP_COLOR,colour);
   ObjectSetInteger(0,key,OBJPROP_FONTSIZE,9);
   ObjectSetInteger(0,key,OBJPROP_SELECTABLE,false);
   ObjectSetInteger(0,key,OBJPROP_HIDDEN,true);
   ObjectSetString(0,key,OBJPROP_FONT,"Consolas");
   ObjectSetString(0,key,OBJPROP_TEXT,text);
   ObjectSetString(0,key,OBJPROP_TOOLTIP,text);
}

void Panel()
{
   string key=Prefix+"panel";
   if(ObjectFind(0,key)<0) ObjectCreate(0,key,OBJ_RECTANGLE_LABEL,0,0,0);
   ObjectSetInteger(0,key,OBJPROP_XDISTANCE,10);
   ObjectSetInteger(0,key,OBJPROP_YDISTANCE,22);
   ObjectSetInteger(0,key,OBJPROP_XSIZE,900);
   ObjectSetInteger(0,key,OBJPROP_YSIZE,162);
   ObjectSetInteger(0,key,OBJPROP_BGCOLOR,C'15,19,25');
   ObjectSetInteger(0,key,OBJPROP_BORDER_TYPE,BORDER_FLAT);
   ObjectSetInteger(0,key,OBJPROP_COLOR,clrDimGray);
   ObjectSetInteger(0,key,OBJPROP_SELECTABLE,false);
   ObjectSetInteger(0,key,OBJPROP_HIDDEN,true);
   ObjectSetInteger(0,key,OBJPROP_BACK,false);
}

void ClearLevels()
{
   string names[]={"entry","stop","target","sweep","shift"};
   for(int i=0;i<ArraySize(names);i++)
   {
      ObjectDelete(0,Prefix+names[i]);
      ObjectDelete(0,Prefix+names[i]+"_text");
   }
   ObjectDelete(0,Prefix+"scenario");
   ObjectDelete(0,Prefix+"risk_box");
   ObjectDelete(0,Prefix+"reward_box");
   ObjectDelete(0,Prefix+"fvg_box");
   ObjectDelete(0,Prefix+"ict");
}

void PriceLevel(const string name,const double price,const string caption,const color colour,
                const datetime at)
{
   string key=Prefix+name;
   if(ObjectFind(0,key)<0) ObjectCreate(0,key,OBJ_HLINE,0,0,price);
   ObjectSetDouble(0,key,OBJPROP_PRICE,price);
   ObjectSetInteger(0,key,OBJPROP_COLOR,colour);
   ObjectSetInteger(0,key,OBJPROP_STYLE,STYLE_DASH);
   ObjectSetInteger(0,key,OBJPROP_WIDTH,1);
   ObjectSetInteger(0,key,OBJPROP_SELECTABLE,false);
   ObjectSetInteger(0,key,OBJPROP_HIDDEN,true);
   ObjectSetString(0,key,OBJPROP_TOOLTIP,caption+" - visual scenario only");
   string label=key+"_text";
   if(ObjectFind(0,label)<0) ObjectCreate(0,label,OBJ_TEXT,0,at,price);
   ObjectMove(0,label,0,at,price);
   ObjectSetInteger(0,label,OBJPROP_ANCHOR,ANCHOR_RIGHT_LOWER);
   ObjectSetInteger(0,label,OBJPROP_COLOR,colour);
   ObjectSetInteger(0,label,OBJPROP_FONTSIZE,9);
   ObjectSetInteger(0,label,OBJPROP_SELECTABLE,false);
   ObjectSetInteger(0,label,OBJPROP_HIDDEN,true);
   ObjectSetString(0,label,OBJPROP_TEXT,caption+" "+DoubleToString(price,_Digits));
}

color BoxColor(const color tone)
{
   uint base=(uint)ChartGetInteger(0,CHART_COLOR_BACKGROUND);
   uint ink=(uint)tone;
   uint r=((ink&255)*3+(base&255)*7)/10;
   uint g=(((ink>>8)&255)*3+((base>>8)&255)*7)/10;
   uint b=(((ink>>16)&255)*3+((base>>16)&255)*7)/10;
   return (color)(r|(g<<8)|(b<<16));
}

void ScenarioBox(const string name,const datetime start,const datetime end,
                 const double entry,const double level,const color colour)
{
   string key=Prefix+name;
   if(ObjectFind(0,key)<0) ObjectCreate(0,key,OBJ_RECTANGLE,0,start,entry,end,level);
   ObjectMove(0,key,0,start,entry);
   ObjectMove(0,key,1,end,level);
   ObjectSetInteger(0,key,OBJPROP_COLOR,BoxColor(colour));
   ObjectSetInteger(0,key,OBJPROP_FILL,true);
   ObjectSetInteger(0,key,OBJPROP_BACK,true);
   ObjectSetInteger(0,key,OBJPROP_SELECTABLE,false);
   ObjectSetInteger(0,key,OBJPROP_HIDDEN,true);
}

void ScenarioPath(const datetime start,const datetime end,const double entry,const double target)
{
   string key=Prefix+"scenario";
   if(ObjectFind(0,key)<0) ObjectCreate(0,key,OBJ_TREND,0,start,entry,end,target);
   ObjectMove(0,key,0,start,entry);
   ObjectMove(0,key,1,end,target);
   ObjectSetInteger(0,key,OBJPROP_RAY_LEFT,false);
   ObjectSetInteger(0,key,OBJPROP_RAY_RIGHT,false);
   ObjectSetInteger(0,key,OBJPROP_STYLE,STYLE_DOT);
   ObjectSetInteger(0,key,OBJPROP_COLOR,target>entry?UpColor:DownColor);
   ObjectSetInteger(0,key,OBJPROP_SELECTABLE,false);
   ObjectSetInteger(0,key,OBJPROP_HIDDEN,true);
   ObjectSetString(0,key,OBJPROP_TOOLTIP,"Conditional path from trigger to target. Timing is illustrative.");
}

void IctLevel(const string name,const string price,const string caption,const color colour,
              const datetime at)
{
   double level=StringToDouble(price);
   if(level>0 && MathIsValidNumber(level))
      PriceLevel(name,level,caption,colour,at);
   else
   {
      ObjectDelete(0,Prefix+name);
      ObjectDelete(0,Prefix+name+"_text");
   }
}

void ShowIct(const string &row[],const bool show_levels)
{
   Label("ict",row[22]!=""?"ICT | "+StringSubstr(row[22],0,73):"",150,GapColor);
   if(!show_levels) return;
   datetime latest=iTime(_Symbol,_Period,0);
   int period=PeriodSeconds(_Period);
   if(latest<=0 || period<=0) return;
   datetime end=latest+14*period;
   IctLevel("sweep",row[23],"SWEPT LEVEL",clrGold,end);
   IctLevel("shift",row[24],"M5 STRUCTURE SHIFT",GapColor,end);
   double low=StringToDouble(row[25]), high=StringToDouble(row[26]);
   if(low>0 && high>low && MathIsValidNumber(low) && MathIsValidNumber(high))
      ScenarioBox("fvg_box",latest+period,end,low,high,GapColor);
   else ObjectDelete(0,Prefix+"fvg_box");
}

string MarketContext(const string &row[])
{
   string context="";
   if(row[17]!="")
   {
      double change=StringToDouble(row[18]);
      context="H1 "+row[17]+" | M15 move "+(change>0?"+":"")+DoubleToString(change,_Digits);
   }
   MqlTick tick;
   if(SymbolInfoTick(_Symbol,tick) && tick.bid>0 && tick.ask>=tick.bid)
   {
      if(context!="") context+=" | ";
      context+="Bid "+DoubleToString(tick.bid,_Digits)+" | Spread "+DoubleToString(tick.ask-tick.bid,_Digits);
   }
   return context;
}

void Message(const string status,const string reason,const string engine="unavailable",
             const string context="",const string levels="")
{
   ClearLevels();
   Panel();
   Label("title","XAUUSD SETUP MONITOR  |  DEMO",30,clrGold);
   Label("state",status+" | Demo bot: "+engine,50,clrWhite);
   Label("market",context,70,clrSilver);
   Label("levels",levels,90,clrSilver);
   Label("reason",StringSubstr(reason,0,103),110,clrSilver);
   Label("source","Preview levels and broker trade levels are separate.",130,clrSilver);
   ChartRedraw();
}

bool ShowPosition(const string engine,const string context)
{
   int matches=0;
   string levels="";
   for(int i=0;i<PositionsTotal();i++)
   {
      ulong ticket=PositionGetTicket(i);
      if(ticket==0 || PositionGetString(POSITION_SYMBOL)!=_Symbol) continue;
      matches++;
      bool buy=PositionGetInteger(POSITION_TYPE)==POSITION_TYPE_BUY;
      double sl=PositionGetDouble(POSITION_SL), tp=PositionGetDouble(POSITION_TP);
      levels=(buy?"BUY":"SELL")+" "+DoubleToString(PositionGetDouble(POSITION_VOLUME),4)+" lots"
             +" | Entry "+DoubleToString(PositionGetDouble(POSITION_PRICE_OPEN),_Digits)
             +" | SL "+(sl>0?DoubleToString(sl,_Digits):"unset")
             +" | TP "+(tp>0?DoubleToString(tp,_Digits):"unset");
   }
   if(matches==0) return false;
   if(matches>1) levels=IntegerToString(matches)+" positions | See the MT5 Trade tab for each fill";
   Message("BROKER POSITION","Values come from the open MT5 demo position.",engine,context,levels);
   return true;
}

void Render()
{
   if(AccountInfoInteger(ACCOUNT_TRADE_MODE)!=ACCOUNT_TRADE_MODE_DEMO)
   {
      Message("BLOCKED","Demo accounts only");return;
   }
   int file=FileOpen(PacketFile,FILE_READ|FILE_CSV|FILE_ANSI|FILE_COMMON|FILE_SHARE_READ|FILE_SHARE_WRITE,';',CP_UTF8);
   if(file==INVALID_HANDLE)
   {
      Message("UNAVAILABLE","Waiting for the read-only preview feed");return;
   }
   string row[27];bool valid=true;
   row[0]=FileReadString(file);
   int count=row[0]=="2"?22:ArraySize(row);
   for(int i=1;i<count;i++)
   {
      if(FileIsEnding(file)){valid=false;break;}
      row[i]=FileReadString(file);
   }
   FileClose(file);
   if(!valid || (row[0]!="2" && row[0]!="3"))
   {
      Message("UNAVAILABLE","Waiting for the updated preview feed");return;
   }
   long login=StringToInteger(row[2]);
   if(row[1]!=_Symbol || row[3]!=AccountInfoString(ACCOUNT_SERVER) || (login!=0 && login!=AccountInfoInteger(ACCOUNT_LOGIN)))
   {
      Message("BLOCKED","Preview identity does not match this chart/account");return;
   }
   string context=MarketContext(row);
   if(login!=0 && ShowPosition(row[15],context)) return;
   datetime now=TimeGMT();
   datetime updated=(datetime)StringToInteger(row[4]);
   datetime expires=(datetime)StringToInteger(row[5]);
   if(updated>now+2 || now-updated>35 || now>=expires)
   {
      Message("STALE / EXPIRED","Old watch levels removed; awaiting fresh data",row[15]);return;
   }
   bool early=row[6]=="SCENARIO";
   bool ict=row[6]=="ICT_WATCH";
   if(row[6]!="WATCH" && !early && !ict)
   {
      string range="";
      if(row[19]!="" && row[20]!="")
         range="Recent M15 range "+DoubleToString(StringToDouble(row[19]),_Digits)
                +" - "+DoubleToString(StringToDouble(row[20]),_Digits);
      Message(row[6],row[14],row[15],context,range);
      ShowIct(row,row[6]=="WAIT");
      ChartRedraw();return;
   }
   if(login==0) {Message("BLOCKED","Watch has no account identity");return;}
   double entry=StringToDouble(row[8]);
   double stop=StringToDouble(row[9]);
   double target=StringToDouble(row[10]);
   bool buy=ict?row[7]=="BUY_LIMIT":row[7]=="BUY_STOP";
   bool sell=ict?row[7]=="SELL_LIMIT":row[7]=="SELL_STOP";
   if(!MathIsValidNumber(entry)||!MathIsValidNumber(stop)||!MathIsValidNumber(target)||entry<=0||stop<=0||target<=0
      || (!buy && !sell) || (buy && !(stop<entry && entry<target)) || (sell && !(target<entry && entry<stop)))
   {
      Message("BLOCKED","Invalid watch-level geometry");return;
   }
   MqlTick tick;
   if(!SymbolInfoTick(_Symbol,tick)) {Message("UNAVAILABLE","Current chart quote is unavailable");return;}
   bool crossed=ict?((buy && tick.ask<=entry)||(sell && tick.bid>=entry))
                   :((buy && tick.ask>=entry)||(sell && tick.bid<=entry));
   if(crossed)
   {
      Message("WATCH CROSSED","The preview price was reached. Await a fresh setup.",row[15],context);
      ShowIct(row,false);
      ChartRedraw();return;
   }
   bool breached=(buy && tick.ask<=stop)||(sell && tick.bid>=stop);
   if(breached)
   {
      Message("SETUP INVALIDATED","Price passed the stop level before the trigger. Await a fresh setup.",row[15],context);
      ShowIct(row,false);
      ChartRedraw();return;
   }
   Panel();
   bool fixture=StringFind(row[16],"SYNTHETIC")>=0;
   string title=ict?"ICT SHADOW SETUP":early?"EARLY SCENARIO":"CONDITIONAL WATCH";
   Label("title",fixture?"SYNTHETIC DISPLAY TEST":"XAUUSD "+title+" | MEASURED 45-DAY REPLAY",30,clrGold);
   Label("state",row[7]+" | Demo bot: "+row[15],50,clrWhite);
   Label("market",context,70,clrSilver);
   Label("levels","Entry "+DoubleToString(entry,_Digits)+"   SL "+DoubleToString(stop,_Digits)
         +"   TP "+DoubleToString(target,_Digits)+(ict?"":" (2R)"),90,clrWhite);
   Label("reason",row[21]!=""?row[21]:"Lot estimate unavailable",110,clrSilver);
   Label("evidence","Historical hit rate of this setup type: see reason line (45d replay, stop-wins-ties)",150,clrOrange);
   string basis=fixture?"Illustrative test":row[14];
   Label("source",basis+" | "+TimeToString(expires,TIME_MINUTES)+" UTC expiry",130,clrSilver);
   datetime latest=iTime(_Symbol,_Period,0);
   int period=PeriodSeconds(_Period);
   if(latest>0 && period>0)
   {
      datetime start=latest+period;
      datetime end=latest+14*period;
      ScenarioBox("risk_box",start,end,entry,stop,DownColor);
      ScenarioBox("reward_box",start,end,entry,target,UpColor);
      ScenarioPath(start,end,entry,target);
      PriceLevel("entry",entry,"TRIGGER "+row[7],buy?UpColor:DownColor,end);
      PriceLevel("stop",stop,"SL",DownColor,end);
      PriceLevel("target",target,"TP",UpColor,end);
   }
   ShowIct(row,true);
   ChartRedraw();
}

int OnInit()
{
   IndicatorSetString(INDICATOR_SHORTNAME,"XAU Setup Preview (visual only)");
   if(_Symbol=="XAUUSD")
      StyleChart();  // cosmetic red/green candles on any XAUUSD chart; Render() still blocks non-demo accounts
   EventSetTimer(2);Render();return(INIT_SUCCEEDED);
}

void OnTimer(){Render();}

int OnCalculate(const int rates_total,const int prev_calculated,const datetime &time[],
                const double &open[],const double &high[],const double &low[],const double &close[],
                const long &tick_volume[],const long &volume[],const int &spread[])
{
   return(rates_total);
}

void OnDeinit(const int reason)
{
   EventKillTimer();ObjectsDeleteAll(0,Prefix);ChartRedraw();
}
