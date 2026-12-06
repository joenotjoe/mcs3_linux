/*
MCS3 controller: one runnable SuperCollider example.

1. MCS3.sc is already installed on this machine. After installing or changing
   the class, choose Language > Recompile Class Library in SuperCollider.
2. Evaluate the entire parenthesized block below, or select all and evaluate.
   No audio server is needed. Create this receiver before starting the bridge
   so it receives the initial controller state.
3. Close the Python GUI tester, then run this in a TERMINAL:
    cd /home/joe/Documents/mcs3_usb
    .venv/bin/python mcs3_osc.py --supercollider
   On another machine, use your checkout directory in the cd command.
   Move the controls and watch the Post window.
   If an older bridge is running, stop it with Ctrl-C first. The new default is
   --shuttle-mode rate; remove --shuttle-mode ticks if it was explicitly set.

Motion callbacks receive: signed relative ticks, direction (-1/0/+1), and
nonnegative speed in ticks/second. No absolute position is sent.
Zero ticks can update speed/direction; [0, 0, 0.0] means stopped.
The outer shuttle ring sends direction/speed only when its position changes,
including a zero state on return to center. Holding it still sends no repeats.
Its ticks field is zero in this default mode; jog ticks remain relative movement.
The latest shuttle state remains in effect while held; silence is not a stop.
Initial state is sent when the bridge starts, and active state is cleared on exit.
Button states: 0 release, 1 press, 2 repeat (if supplied by evdev).
Wrap any callback work that changes a GUI in { ... }.defer.
*/
(
// Free the previous receiver when evaluating this example again.
~mcs3.tryPerform(\free);
~mcs3 = MCS3(
    port: 57120,
    source: NetAddr("127.0.0.1", nil), // Any source port on localhost.
    jogAction: { |ticks, direction, speed|
        [\jog, \ticks, ticks, \direction, direction, \ticksPerSecond, speed].postln;

        // A message may contain several ticks. Run one action for each tick.
        // Zero-tick speed/stop updates do not trigger these actions.
        ticks.abs.do {
            if(ticks > 0) {
                "one jog tick up".postln;
                // Put your increment action here.
            } {
                "one jog tick down".postln;
                // Put your decrement action here.
            };
        };
    },
    shuttleAction: { |ticks, direction, speed|
        [\shuttle, \direction, direction, \ticksPerSecond, speed].postln;
        // Update your shuttle state here, including initial and exit state.
        // Holding the ring still produces no repeated callbacks.
    },
    buttonAction: { |name, state|
        [\button, name, state].postln;
        if((name == \play) and: { state == 1 }) {
            "Play pressed".postln;
            // Put your playback code here.
        };
    }
);

// Helpers are defined here; they do not run until you call them.
~mcs3Status = {
    [\jog, ~mcs3.jogTicks, ~mcs3.jogDirection, ~mcs3.jogSpeed].postln;
    [\shuttle, ~mcs3.shuttleTicks, ~mcs3.shuttleDirection, ~mcs3.shuttleSpeed].postln;
    [\play, ~mcs3.buttonState(\play)].postln;
};
~mcs3Stop = { ~mcs3.free; "MCS3 receiver stopped".postln };

"MCS3 listening on UDP 57120. Start the Python bridge and move the controls.".postln;
"Inspect: ~mcs3Status.value;   Stop: ~mcs3Stop.value;".postln;
)

/*
Optional commands to evaluate separately later:

~mcs3Status.value;
~mcs3.jogTicks;
~mcs3.jogDirection;
~mcs3.jogSpeed;
~mcs3.shuttleTicks;
~mcs3.shuttleDirection;
~mcs3.shuttleSpeed;
~mcs3.buttonState(\play);
MCS3.buttonNames;

Replace a callback later if desired:
~mcs3.jogAction = { |ticks, direction, speed|
    if(ticks != 0) { [ticks, direction, speed].postln };
};

Stop listening when finished (Ctrl+. leaves the receiver active):
~mcs3Stop.value;

Rerun the main block to restart the receiver. Restart the Python bridge afterward
to resend the initial state, or move the controls to produce fresh updates.
Stop the Python bridge with Ctrl-C in its terminal.
*/
