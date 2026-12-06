from .S000007_breakout_seven import SignalSeven, schema


class EventSeven(SignalSeven):
    strategy_id = 'ES000007'
    parameter_schema = schema(True)
