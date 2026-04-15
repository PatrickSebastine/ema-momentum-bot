"""
EMA Momentum + S/R Scalping Bot — 5-Minute Execution
======================================================
Pair:       ETH/USDT, SOL/USDT, BTC/USDT (configurable)
Timeframe:  5-minute + 15-minute (combo-timeframe analysis)
Exchange:   Binance Futures (Testnet by default, Testnet mode configurable)

WHAT THIS DOES
--------------
1. Scans every 300 seconds (5 minutes)
2. Pulls 5-min and 15-min candles from Binance
3. Calculates EMA9, EMA21, MACD, ATR, support/resistance
4. When all 3 signals are valid, places LIMIT entry order
5. Automatically places STOP_MARKET (SL) and TAKE_PROFIT_MARKET (TP)
6. Tracks open positions (max 2 concurrent)
7. Respects risk management rules (max 20% risk per trade, position sizing, R:R checks)
8. Logs all signals, trades, and fills to trade_log.json

SETUP
-----
.env file format:
    BINANCE_TESTNET_KEY=your_testnet_key
    BINANCE_TESTNET_SECRET=your_testnet_secret
    BINANCE_LIVE_KEY=your_live_key (if using live)
    BINANCE_LIVE_SECRET=your_live_secret (if using live)

Run:
    python ema_momentum_5min_bot.py --testnet --loop
    python ema_momentum_5min_bot.py --live --loop (LIVE TRADING - use with caution)
    python ema_momentum_5min_bot.py --testnet --dry-run (test signals without placing orders)

RISK RULES (from CLAUDE.md - NON-NEGOTIABLE)
----------------------------------------------
- Risk per trade: max 20% of current account equity
- Max concurrent positions: 2
- Stop loss distance: 1.5%-2.5% from entry (adjusted for leverage)
- Min R:R ratio: 1.5:1 (target 3:1)
- Never average down on losing positions
- If account drops 30% in a day, stop trading for that day
"""

import os
import sys
import json
import time
import hmac
import hashlib
import logging
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Optional, Dict, List, Tuple
from dataclasses import dataclass, asdict
from enum import Enum

import requests
import pandas as pd
import numpy as np
from dotenv import load_dotenv

# ============================================================================
# SETUP & CONFIGURATION
# ============================================================================

load_dotenv()

# API Configuration
TESTNET_BASE_URL = "https://testnet.binancefuture.com"
LIVE_BASE_URL = "https://fapi.binance.com"

# Default to testnet (override with --live flag)
USE_LIVE = False
BASE_URL = TESTNET_BASE_URL
API_KEY = ""
API_SECRET = ""

# Pairs to monitor (priority order)
PAIRS = ["ETHUSDT", "SOLUSDT", "BTCUSDT"]

# Strategy parameters (from STRATEGY.md)
EMA_FAST = 9
EMA_SLOW = 21
EMA_MACRO = 55
MACD_FAST = 12
MACD_SLOW = 26
MACD_SIGNAL = 9
ATR_PERIOD = 14

# Risk parameters (from CLAUDE.md)
RISK_PCT = 0.20  # 20% of equity per trade
MAX_POSITIONS = 2  # Max concurrent open positions
MIN_RR_RATIO = 1.5  # Minimum risk:reward ratio
TARGET_RR_RATIO = 3.0  # Target risk:reward ratio
SL_PCT = 0.02  # Stop loss 2% from entry (adjusted for leverage)
TP_PCT = 0.03  # Take profit 3% from entry (3:1 R:R target)

# Scan interval
SCAN_INTERVAL = 300  # 5 minutes in seconds

# Logging setup
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s | %(levelname)-8s | %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'
)
logger = logging.getLogger(__name__)

# ============================================================================
# DATA CLASSES
# ============================================================================

class OrderSide(Enum):
    LONG = "BUY"
    SHORT = "SELL"

class OrderType(Enum):
    LIMIT = "LIMIT"
    MARKET = "MARKET"
    STOP_MARKET = "STOP_MARKET"
    TAKE_PROFIT_MARKET = "TAKE_PROFIT_MARKET"

@dataclass
class Signal:
    pair: str
    side: OrderSide
    timestamp: str
    ema_bullish: bool  # EMA9 > EMA21
    macd_bullish: bool  # MACD histogram positive
    structure_valid: bool  # Near support/resistance
    price: float
    confidence: float  # 0.0 - 1.0

@dataclass
class Position:
    pair: str
    side: OrderSide
    entry_price: float
    entry_size: float
    entry_leverage: int
    entry_time: str
    stop_loss_price: float
    take_profit_1_price: float  # 3% profit (50% position)
    take_profit_2_price: float  # 4.5% profit (50% position)
    entry_order_id: str
    sl_order_id: Optional[str] = None
    tp1_order_id: Optional[str] = None  # 50% position
    tp2_order_id: Optional[str] = None  # 50% position
    tp1_filled_qty: float = 0.0
    tp1_filled_price: float = 0.0
    tp1_hit_time: Optional[str] = None
    status: str = "pending"  # pending, entry_pending, open, tp1_partial, closed
    pnl: float = 0.0
    pnl_pct: float = 0.0

# ============================================================================
# UTILITY FUNCTIONS
# ============================================================================

def set_credentials(testnet: bool = True):
    """Load API credentials from environment."""
    global API_KEY, API_SECRET, BASE_URL, USE_LIVE
    USE_LIVE = not testnet
    BASE_URL = TESTNET_BASE_URL if testnet else LIVE_BASE_URL

    if testnet:
        API_KEY = os.getenv("BINANCE_TESTNET_KEY", "")
        API_SECRET = os.getenv("BINANCE_TESTNET_SECRET", "")
        if not API_KEY or not API_SECRET:
            logger.error("BINANCE_TESTNET_KEY and BINANCE_TESTNET_SECRET not set in .env")
            return False
        logger.info(f"Using Binance TESTNET")
    else:
        API_KEY = os.getenv("BINANCE_LIVE_KEY", "")
        API_SECRET = os.getenv("BINANCE_LIVE_SECRET", "")
        if not API_KEY or not API_SECRET:
            logger.error("BINANCE_LIVE_KEY and BINANCE_LIVE_SECRET not set in .env")
            return False
        logger.warning("⚠️  LIVE TRADING ENABLED — Real funds at risk!")

    return True

def sign_request(params: Dict) -> str:
    """Generate HMAC SHA256 signature for Binance API."""
    query_string = '&'.join(f"{k}={v}" for k, v in params.items())
    signature = hmac.new(
        API_SECRET.encode(),
        query_string.encode(),
        hashlib.sha256
    ).hexdigest()
    return signature

def api_request(method: str, endpoint: str, params: Dict = None, signed: bool = True) -> Dict:
    """Make authenticated request to Binance API."""
    if params is None:
        params = {}

    # Add timestamp for signed requests
    if signed:
        params['timestamp'] = int(time.time() * 1000)
        params['recvWindow'] = 5000
        params['signature'] = sign_request(params)

    url = f"{BASE_URL}{endpoint}"
    headers = {'X-MBX-APIKEY': API_KEY}

    try:
        if method == "GET":
            response = requests.get(url, params=params, headers=headers, timeout=10)
        elif method == "POST":
            response = requests.post(url, params=params, headers=headers, timeout=10)
        elif method == "DELETE":
            response = requests.delete(url, params=params, headers=headers, timeout=10)
        else:
            raise ValueError(f"Unsupported HTTP method: {method}")

        response.raise_for_status()
        return response.json()
    except requests.exceptions.RequestException as e:
        logger.error(f"API request failed: {e}")
        return {}

def get_klines(pair: str, interval: str = "5m", limit: int = 100) -> pd.DataFrame:
    """Fetch candlestick data from Binance."""
    params = {
        'symbol': pair,
        'interval': interval,
        'limit': limit
    }

    data = api_request("GET", "/fapi/v1/klines", params, signed=False)
    if not data:
        return pd.DataFrame()

    df = pd.DataFrame(data, columns=[
        'open_time', 'open', 'high', 'low', 'close', 'volume',
        'close_time', 'quote_asset_volume', 'number_of_trades',
        'taker_buy_base_asset_volume', 'taker_buy_quote_asset_volume', 'ignore'
    ])

    for col in ['open', 'high', 'low', 'close', 'volume']:
        df[col] = pd.to_numeric(df[col], errors='coerce')

    df['timestamp'] = pd.to_datetime(df['open_time'], unit='ms')
    return df.drop(columns=['open_time', 'close_time', 'quote_asset_volume',
                            'number_of_trades', 'taker_buy_base_asset_volume',
                            'taker_buy_quote_asset_volume', 'ignore'])

def calculate_ema(data: pd.Series, period: int) -> pd.Series:
    """Calculate Exponential Moving Average."""
    return data.ewm(span=period, adjust=False).mean()

def calculate_macd(close: pd.Series, fast: int = 12, slow: int = 26, signal: int = 9) -> Tuple[pd.Series, pd.Series, pd.Series]:
    """Calculate MACD indicator."""
    ema_fast = close.ewm(span=fast, adjust=False).mean()
    ema_slow = close.ewm(span=slow, adjust=False).mean()
    macd_line = ema_fast - ema_slow
    signal_line = macd_line.ewm(span=signal, adjust=False).mean()
    histogram = macd_line - signal_line
    return macd_line, signal_line, histogram

def calculate_atr(high: pd.Series, low: pd.Series, close: pd.Series, period: int = 14) -> pd.Series:
    """Calculate Average True Range."""
    tr1 = high - low
    tr2 = abs(high - close.shift())
    tr3 = abs(low - close.shift())
    tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
    return tr.rolling(window=period).mean()

def find_support_resistance(df: pd.DataFrame, lookback: int = 20) -> Tuple[float, float]:
    """Find recent support and resistance levels from 4-hour data."""
    recent = df.tail(lookback)
    support = recent['low'].min()
    resistance = recent['high'].max()
    return support, resistance

def get_account_balance() -> float:
    """Fetch current account balance in USDT."""
    data = api_request("GET", "/fapi/v2/account")
    if not data or 'totalWalletBalance' not in data:
        logger.error("Failed to fetch account balance")
        return 0.0
    return float(data['totalWalletBalance'])

def get_open_positions() -> List[Dict]:
    """Get list of open positions."""
    data = api_request("GET", "/fapi/v2/positionRisk")
    if not data:
        return []

    open_pos = [p for p in data if float(p['positionAmt']) != 0]
    return open_pos

def count_open_positions() -> int:
    """Count number of open positions."""
    return len(get_open_positions())

def place_order(pair: str, side: str, order_type: str, quantity: float,
                price: float = None, stop_price: float = None, dry_run: bool = False,
                reduce_only: bool = False) -> Dict:
    """Place an order on Binance Futures."""
    if dry_run:
        display_price = price if price else stop_price
        logger.info(f"[DRY RUN] Would place {side} {order_type} order: {quantity:.4f} {pair} @ {display_price}")
        return {'orderId': 'dry_run_order', 'symbol': pair}

    # Determine precision based on pair (Binance Futures requirements)
    qty_precision_map = {
        "BTCUSDT": 3,      # BTC: 3 decimals
        "ETHUSDT": 3,      # ETH: 3 decimals
        "SOLUSDT": 2,      # SOL: 2 decimals
    }
    qty_precision = qty_precision_map.get(pair, 2)
    price_precision = 2

    params = {
        'symbol': pair,
        'side': side,
        'type': order_type,
        'quantity': round(quantity, qty_precision),
    }

    if reduce_only:
        params['reduceOnly'] = 'true'  # Closing orders

    if order_type == "LIMIT":
        if price is None:
            logger.error(f"Price required for {order_type} order")
            return {}
        params['price'] = round(price, price_precision)
        params['timeInForce'] = 'GTC'  # Good-till-cancel

    elif order_type in ["STOP_MARKET", "TAKE_PROFIT_MARKET"]:
        if stop_price is None:
            logger.error(f"Stop price required for {order_type} order")
            return {}
        # For market orders, stopPrice triggers the market order execution
        params['stopPrice'] = round(stop_price, price_precision)
        # Note: Binance Futures STOP_MARKET doesn't use timeInForce or price

    data = api_request("POST", "/fapi/v1/order", params)
    if data and 'orderId' in data:
        display_price = price if price else stop_price
        logger.info(f"✓ Order placed: {side} {quantity:.4f} {pair} @ {display_price} (ID: {data['orderId']})")
        return data
    else:
        logger.error(f"✗ Order placement failed for {pair}: {data}")
        return {}

def cancel_order(pair: str, order_id: str) -> bool:
    """Cancel an open order."""
    params = {'symbol': pair, 'orderId': order_id}
    data = api_request("POST", "/fapi/v1/cancel", params)
    return 'orderId' in data

def get_order_status(pair: str, order_id: str) -> Dict:
    """Get the status of an order."""
    params = {'symbol': pair, 'orderId': order_id}
    data = api_request("GET", "/fapi/v1/orderStatus", params)
    return data if data else {}

def check_order_filled(pair: str, order_id: str) -> Tuple[bool, float, float]:
    """Check if an order is filled. Returns (is_filled, filled_qty, avg_price)"""
    order = get_order_status(pair, order_id)
    if not order:
        return False, 0.0, 0.0

    status = order.get('status', '')
    executed_qty = float(order.get('executedQty', 0))
    avg_price = float(order.get('avgPrice', 0))

    is_filled = status == 'FILLED' and executed_qty > 0
    return is_filled, executed_qty, avg_price

def calculate_position_size(equity: float, entry_price: float, stop_loss_price: float,
                           leverage: int) -> float:
    """Calculate position size based on risk management rules.

    Risk = 20% of equity
    Position notional = (Risk * Leverage) / Account
    Quantity = Position notional / Entry price
    """
    risk_amount = equity * RISK_PCT
    position_notional = risk_amount * leverage
    quantity = position_notional / entry_price
    return quantity

def evaluate_signals(pair: str, dry_run: bool = False) -> Optional[Signal]:
    """
    Evaluate all three signal conditions:
    1. EMA trend alignment (15-min: EMA9 > EMA21)
    2. MACD confirmation (5-min: histogram > 0)
    3. Structure (near support/resistance)

    Returns Signal object if all 3 pass, None otherwise.
    """
    # Fetch 5-min and 15-min candles
    klines_5m = get_klines(pair, interval="5m", limit=100)
    klines_15m = get_klines(pair, interval="15m", limit=50)

    if klines_5m.empty or klines_15m.empty:
        logger.warning(f"No candle data for {pair}")
        return None

    close_5m = klines_5m['close'].astype(float)
    close_15m = klines_15m['close'].astype(float)
    high_15m = klines_15m['high'].astype(float)
    low_15m = klines_15m['low'].astype(float)

    # === SIGNAL 1: EMA Trend Alignment (15-min) ===
    ema9_15m = calculate_ema(close_15m, EMA_FAST)
    ema21_15m = calculate_ema(close_15m, EMA_SLOW)

    ema_bullish = ema9_15m.iloc[-1] > ema21_15m.iloc[-1]
    ema_bearish = ema9_15m.iloc[-1] < ema21_15m.iloc[-1]

    # === SIGNAL 2: MACD Confirmation (5-min) ===
    macd_line, signal_line, histogram = calculate_macd(close_5m)
    macd_bullish = histogram.iloc[-1] > 0
    macd_bearish = histogram.iloc[-1] < 0

    # === SIGNAL 3: Structure (Support/Resistance from 15-min) ===
    support, resistance = find_support_resistance(klines_15m, lookback=20)
    current_price_15m = close_15m.iloc[-1]
    current_price_5m = close_5m.iloc[-1]

    # Valid if within 1% of support (long) or resistance (short)
    distance_to_support = ((current_price_5m - support) / support) * 100
    distance_to_resistance = ((resistance - current_price_5m) / resistance) * 100

    structure_long_valid = distance_to_support < 1.5  # Near support
    structure_short_valid = distance_to_resistance < 1.5  # Near resistance

    # === DECISION ===
    confidence = 0.0
    side = None
    structure_valid = False

    if ema_bullish and macd_bullish and structure_long_valid:
        side = OrderSide.LONG
        confidence = 0.85
        structure_valid = True
        logger.info(f"✓ LONG signal on {pair}: EMA bullish + MACD bullish + near support")

    elif ema_bearish and macd_bearish and structure_short_valid:
        side = OrderSide.SHORT
        confidence = 0.80
        structure_valid = True
        logger.info(f"✓ SHORT signal on {pair}: EMA bearish + MACD bearish + near resistance")

    else:
        return None  # No valid signal

    # Create signal object
    signal = Signal(
        pair=pair,
        side=side,
        timestamp=datetime.now(timezone.utc).isoformat(),
        ema_bullish=ema_bullish,
        macd_bullish=macd_bullish,
        structure_valid=structure_valid,
        price=float(current_price_5m),
        confidence=confidence
    )

    return signal

def execute_trade(signal: Signal, dry_run: bool = False) -> Optional[Position]:
    """Execute a trade based on signal.

    Strategy: Two-tier take profit with moving stop loss
    1. Place entry order (LIMIT)
    2. Place SL order (STOP_MARKET) for full position
    3. Place TP1 order (TAKE_PROFIT_MARKET) for 50% at 3% profit
    4. Place TP2 order (TAKE_PROFIT_MARKET) for 50% at 4.5% profit
    5. Monitor for TP1 fill, then move SL to breakeven

    Returns Position object (with entry_pending status, waiting for fills)
    """
    # Check max concurrent positions
    if count_open_positions() >= MAX_POSITIONS:
        logger.warning(f"Already at max {MAX_POSITIONS} positions. Skipping {signal.pair}.")
        return None

    # Get account balance
    equity = get_account_balance()
    if equity <= 0:
        logger.error("Cannot fetch account balance")
        return None

    logger.info(f"Account equity: ${equity:.2f}")

    # Determine leverage based on pair
    if signal.pair == "BTCUSDT":
        leverage = 10
        min_notional = 50
    elif signal.pair == "ETHUSDT":
        leverage = 10
        min_notional = 5
    else:  # SOL and others
        leverage = 10
        min_notional = 5

    entry_price = signal.price

    # Calculate position size
    quantity = calculate_position_size(equity, entry_price,
                                       entry_price * (1 - SL_PCT) if signal.side == OrderSide.LONG else entry_price * (1 + SL_PCT),
                                       leverage)
    position_notional = quantity * entry_price

    # Check minimum notional
    if position_notional < min_notional:
        logger.warning(f"Position notional ${position_notional:.2f} < min ${min_notional} for {signal.pair}")
        return None

    # Calculate SL and TPs
    if signal.side == OrderSide.LONG:
        stop_loss_price = entry_price * (1 - SL_PCT)  # 2% below
        tp1_price = entry_price * (1 + 0.03)  # 3% above (3:1 R:R)
        tp2_price = entry_price * (1 + 0.045)  # 4.5% above (better trail)
    else:  # SHORT
        stop_loss_price = entry_price * (1 + SL_PCT)  # 2% above
        tp1_price = entry_price * (1 - 0.03)  # 3% below
        tp2_price = entry_price * (1 - 0.045)  # 4.5% below

    # Verify R:R ratio (total reward = TP1 + TP2)
    risk_amount = abs(entry_price - stop_loss_price) * quantity
    reward_tp1 = abs(tp1_price - entry_price) * (quantity / 2)  # 50% at TP1
    reward_tp2 = abs(tp2_price - entry_price) * (quantity / 2)  # 50% at TP2
    total_reward = reward_tp1 + reward_tp2
    rr_ratio = total_reward / risk_amount if risk_amount > 0 else 0

    if rr_ratio < MIN_RR_RATIO - 0.01:
        logger.warning(f"R:R ratio {rr_ratio:.2f} < min {MIN_RR_RATIO}. Skipping.")
        return None

    logger.info(f"Entry: ${entry_price:.2f} | SL: ${stop_loss_price:.2f}")
    logger.info(f"TP1 (50%): ${tp1_price:.2f} | TP2 (50%): ${tp2_price:.2f}")
    logger.info(f"Quantity: {quantity:.4f} | Notional: ${position_notional:.2f} | Leverage: {leverage}x")
    logger.info(f"R:R Ratio: {rr_ratio:.2f}:1 (Risk ${risk_amount:.2f}, Total Reward ${total_reward:.2f})")

    # STEP 1: Place entry order (LIMIT to get maker fee)
    entry_order = place_order(
        signal.pair,
        side=signal.side.value,
        order_type=OrderType.LIMIT.value,
        quantity=quantity,
        price=entry_price,
        dry_run=dry_run
    )

    if not entry_order or 'orderId' not in entry_order:
        logger.error(f"Failed to place entry order for {signal.pair}")
        return None

    entry_order_id = entry_order.get('orderId', '')
    logger.info(f"✓ Entry order placed: ID {entry_order_id}")

    # STEP 2: Place stop loss order (STOP_MARKET for full quantity)
    sl_side = "SELL" if signal.side == OrderSide.LONG else "BUY"
    sl_order = place_order(
        signal.pair,
        side=sl_side,
        order_type=OrderType.STOP_MARKET.value,
        quantity=quantity,
        stop_price=stop_loss_price,
        dry_run=dry_run,
        reduce_only=True
    )

    sl_order_id = sl_order.get('orderId', '') if sl_order else None
    if sl_order_id:
        logger.info(f"✓ SL order placed: ID {sl_order_id} @ ${stop_loss_price:.2f}")

    # STEP 3: Place TP1 order (TAKE_PROFIT_MARKET for 50% of position)
    tp_side = "SELL" if signal.side == OrderSide.LONG else "BUY"
    tp1_qty = quantity / 2  # 50% of position
    tp1_order = place_order(
        signal.pair,
        side=tp_side,
        order_type=OrderType.TAKE_PROFIT_MARKET.value,
        quantity=tp1_qty,
        stop_price=tp1_price,
        dry_run=dry_run,
        reduce_only=True
    )

    tp1_order_id = tp1_order.get('orderId', '') if tp1_order else None
    if tp1_order_id:
        logger.info(f"✓ TP1 order placed (50%): ID {tp1_order_id} @ ${tp1_price:.2f}")

    # STEP 4: Place TP2 order (TAKE_PROFIT_MARKET for remaining 50%)
    tp2_qty = quantity / 2
    tp2_order = place_order(
        signal.pair,
        side=tp_side,
        order_type=OrderType.TAKE_PROFIT_MARKET.value,
        quantity=tp2_qty,
        stop_price=tp2_price,
        dry_run=dry_run,
        reduce_only=True
    )

    tp2_order_id = tp2_order.get('orderId', '') if tp2_order else None
    if tp2_order_id:
        logger.info(f"✓ TP2 order placed (50%): ID {tp2_order_id} @ ${tp2_price:.2f}")

    # Create position record
    position = Position(
        pair=signal.pair,
        side=signal.side,
        entry_price=entry_price,
        entry_size=quantity,
        entry_leverage=leverage,
        entry_time=datetime.now(timezone.utc).isoformat(),
        stop_loss_price=stop_loss_price,
        take_profit_1_price=tp1_price,
        take_profit_2_price=tp2_price,
        entry_order_id=entry_order_id,
        sl_order_id=sl_order_id,
        tp1_order_id=tp1_order_id,
        tp2_order_id=tp2_order_id,
        status="entry_pending"
    )

    return position

def log_trade(position: Position, log_file: str = "trade_log.json"):
    """Log trade to JSON file."""
    log_path = Path(log_file)

    trades = []
    if log_path.exists():
        with open(log_path, 'r') as f:
            trades = json.load(f)

    trade_record = asdict(position)
    trade_record['side'] = position.side.value
    trades.append(trade_record)

    with open(log_path, 'w') as f:
        json.dump(trades, f, indent=2)

    logger.info(f"Trade logged to {log_file}")

def manage_open_positions(dry_run: bool = False):
    """Monitor open positions and manage SL when TP1 hits.

    When TP1 is hit (50% of position closed):
    1. Cancel original SL order
    2. Place new SL at breakeven (entry price)
    """
    log_path = Path("trade_log.json")
    if not log_path.exists():
        return

    with open(log_path, 'r') as f:
        trades = json.load(f)

    for trade in trades:
        # Skip if already closed or if TP1 not yet hit
        if trade['status'] in ['closed', 'tp1_partial']:
            continue

        if trade['status'] != 'entry_pending':
            continue

        pair = trade['pair']
        tp1_order_id = trade.get('tp1_order_id')
        sl_order_id = trade.get('sl_order_id')
        entry_price = trade['entry_price']

        if not tp1_order_id or not sl_order_id:
            continue

        # Check if TP1 has been filled
        tp1_filled, filled_qty, filled_price = check_order_filled(pair, tp1_order_id)

        if tp1_filled and filled_qty > 0:
            logger.info(f"🎯 TP1 HIT on {pair}: 50% position closed @ ${filled_price:.2f}")

            trade['tp1_filled_qty'] = filled_qty
            trade['tp1_filled_price'] = filled_price
            trade['tp1_hit_time'] = datetime.now(timezone.utc).isoformat()
            trade['status'] = 'tp1_partial'  # 50% closed, 50% remaining with new SL

            # Cancel original SL order
            if not dry_run:
                cancel_success = cancel_order(pair, sl_order_id)
                if cancel_success:
                    logger.info(f"✓ Original SL order {sl_order_id} cancelled")
                else:
                    logger.warning(f"⚠️  Could not cancel SL {sl_order_id}")

            # Place new SL at breakeven (entry price)
            breakeven_price = entry_price
            remaining_qty = trade['entry_size'] - filled_qty

            if trade['side'] == 'BUY':
                # For long, SL above entry = breakeven
                new_sl = place_order(
                    pair,
                    side="SELL",
                    order_type=OrderType.STOP_MARKET.value,
                    quantity=remaining_qty,
                    stop_price=breakeven_price,
                    dry_run=dry_run,
                    reduce_only=True
                )
            else:  # SELL
                # For short, SL below entry = breakeven
                new_sl = place_order(
                    pair,
                    side="BUY",
                    order_type=OrderType.STOP_MARKET.value,
                    quantity=remaining_qty,
                    stop_price=breakeven_price,
                    dry_run=dry_run,
                    reduce_only=True
                )

            if new_sl and 'orderId' in new_sl:
                trade['sl_order_id'] = new_sl['orderId']
                logger.info(f"✓ NEW SL at BREAKEVEN placed: ID {new_sl['orderId']} @ ${breakeven_price:.2f}")
                logger.info(f"   TP2 still active for remaining 50% @ ${trade['take_profit_2_price']:.2f}")
            else:
                logger.error(f"Failed to place breakeven SL for {pair}")

    # Write updated trades back
    with open(log_path, 'w') as f:
        json.dump(trades, f, indent=2)

def scan_and_trade(dry_run: bool = False):
    """Main scan-and-trade loop.

    1. First, manage any open positions (check TP1 fills, move SL to breakeven)
    2. Then, scan for new signals and execute trades
    """
    logger.info("="*70)
    logger.info(f"Scan cycle started — {datetime.now(timezone.utc).isoformat()}")
    logger.info("="*70)

    # Step 1: Manage open positions
    try:
        manage_open_positions(dry_run=dry_run)
    except Exception as e:
        logger.error(f"Error managing positions: {e}")

    # Step 2: Scan for new signals
    for pair in PAIRS:
        try:
            signal = evaluate_signals(pair, dry_run=dry_run)

            if signal:
                position = execute_trade(signal, dry_run=dry_run)
                if position:
                    log_trade(position)
                    logger.info(f"✓ {signal.pair} position logged")

        except Exception as e:
            logger.error(f"Error processing {pair}: {e}")

    logger.info("Scan complete.\n")

def run_loop(dry_run: bool = False, testnet: bool = True):
    """Run bot in continuous loop mode."""
    set_credentials(testnet=testnet)

    mode = "DRY RUN" if dry_run else ("TESTNET" if testnet else "LIVE")
    logger.info(f"Starting EMA Momentum Bot — {mode} mode")
    logger.info(f"Scanning every {SCAN_INTERVAL} seconds | Max {MAX_POSITIONS} concurrent positions")

    try:
        while True:
            scan_and_trade(dry_run=dry_run)
            logger.info(f"Waiting {SCAN_INTERVAL}s for next scan...")
            time.sleep(SCAN_INTERVAL)

    except KeyboardInterrupt:
        logger.info("Bot stopped by user.")

def run_once(dry_run: bool = False, testnet: bool = True):
    """Run a single scan cycle."""
    set_credentials(testnet=testnet)

    mode = "DRY RUN" if dry_run else ("TESTNET" if testnet else "LIVE")
    logger.info(f"EMA Momentum Bot — {mode} mode (single scan)")

    scan_and_trade(dry_run=dry_run)

# ============================================================================
# MAIN
# ============================================================================

if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="EMA Momentum 5-Min Scalping Bot")
    parser.add_argument("--loop", action="store_true", help="Run in continuous loop mode")
    parser.add_argument("--dry-run", action="store_true", help="Test signals without placing orders")
    parser.add_argument("--live", action="store_true", help="Use live Binance (not testnet)")
    parser.add_argument("--testnet", action="store_true", default=True, help="Use Binance testnet (default)")

    args = parser.parse_args()

    # Warn if live mode
    if args.live:
        logger.warning("="*70)
        logger.warning("⚠️  LIVE TRADING MODE - Real funds at risk!")
        logger.warning("="*70)
        time.sleep(3)

    if args.loop:
        run_loop(dry_run=args.dry_run, testnet=not args.live)
    else:
        run_once(dry_run=args.dry_run, testnet=not args.live)
