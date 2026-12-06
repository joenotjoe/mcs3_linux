// Receiver for mcs3_osc.py --supercollider. No audio server is required.
// OSCFunc API: https://doc.sccode.org/Classes/OSCFunc.html
MCS3 {
    var <port, <source, <isRunning = false;
    var <>jogAction, <>shuttleAction, <>buttonAction;
    var <jogTicks = 0, <jogDirection = 0, <jogSpeed = 0.0;
    var <shuttleTicks = 0, <shuttleDirection = 0, <shuttleSpeed = 0.0;
    var responders, buttonStates;

    *new { |port = 57120, source, jogAction, shuttleAction, buttonAction|
        ^super.new.init(port, source, jogAction, shuttleAction, buttonAction)
    }

    *buttonNames {
        ^#[f1, f2, f3, f4, f5, f6, w1, w2, w3, w4, w5, w6, w7,
            left, right, up, down, rewind, fast_forward, stop, play, record]
    }

    init { |inPort, inSource, inJogAction, inShuttleAction, inButtonAction|
        if(inPort.isInteger.not or: { inPort < 1 or: { inPort > 65535 } }) {
            Error("MCS3: port must be an integer from 1 to 65535").throw;
        };
        if(inSource.notNil and: { inSource.isKindOf(NetAddr).not }) {
            Error("MCS3: source must be a NetAddr or nil").throw;
        };
        if(thisProcess.openUDPPort(inPort).not) {
            Error("MCS3: cannot open UDP port %".format(inPort)).throw;
        };
        port = inPort;
        source = inSource;
        jogAction = inJogAction;
        shuttleAction = inShuttleAction;
        buttonAction = inButtonAction;
        buttonStates = IdentityDictionary.new;
        responders = List.new;
        responders.add(OSCFunc({ |msg| this.receiveMotion(\jog, msg) },
            '/mcs3/jog', source, port).fix);
        responders.add(OSCFunc({ |msg| this.receiveMotion(\shuttle, msg) },
            '/mcs3/shuttle', source, port).fix);
        this.class.buttonNames.do { |name|
            buttonStates[name] = 0;
            responders.add(OSCFunc({ |msg| this.receiveButton(name, msg) },
                ("/mcs3/button/" ++ name).asSymbol, source, port).fix);
        };
        isRunning = true;
        ^this
    }

    receiveMotion { |control, msg|
        var ticks, direction, speed;
        // Reject the older one-value OSC format and malformed messages.
        if(msg.size != 4) { ^this };
        ticks = msg[1];
        direction = msg[2];
        speed = msg[3];
        if(ticks.isInteger.not or: { direction.isInteger.not }) { ^this };
        if(#[-1, 0, 1].includes(direction).not) { ^this };
        if(speed.isKindOf(SimpleNumber).not) { ^this };
        // These comparisons also reject NaN and infinite rates.
        if((speed >= 0 and: { speed < inf }).not) { ^this };
        speed = speed.asFloat;
        if(control == \jog) {
            jogTicks = ticks;
            jogDirection = direction;
            jogSpeed = speed;
            jogAction.value(ticks, direction, speed);
        } {
            shuttleTicks = ticks;
            shuttleDirection = direction;
            shuttleSpeed = speed;
            shuttleAction.value(ticks, direction, speed);
        };
        ^this
    }

    receiveButton { |name, msg|
        if(msg.size != 2) { ^this };
        if(msg[1].isInteger.not or: { #[0, 1, 2].includes(msg[1]).not }) { ^this };
        buttonStates[name] = msg[1];
        buttonAction.value(name, msg[1]);
        ^this
    }

    buttonState { |name|
        ^buttonStates[name.asSymbol]
    }

    free {
        // Each instance owns its responders; shared language ports stay open.
        responders.do(_.free);
        responders.clear;
        isRunning = false;
        jogTicks = jogDirection = shuttleTicks = shuttleDirection = 0;
        jogSpeed = shuttleSpeed = 0.0;
        buttonStates.keys.do { |name| buttonStates[name] = 0 };
        ^this
    }
}
