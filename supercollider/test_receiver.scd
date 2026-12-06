// Executed by test_receiver.py with an isolated class library and UDP port.
(
var assert, sourcePort, otherPort, primary, secondary, ignoredSource, ignoredPort;
var jog = List.new, shuttle = List.new, buttons = List.new;
var secondaryCount = 0, filteredCount = 0, checks;

assert = { |condition, label|
    if(condition.not) {
        ("MCS3_TEST_FAIL: " ++ label).postln;
        1.exit;
    };
};
sourcePort = thisProcess.argv[0].asInteger;
otherPort = thisProcess.argv[1].asInteger;
primary = MCS3(NetAddr.langPort, NetAddr("127.0.0.1", sourcePort),
    { |ticks, direction, speed| jog.add([ticks, direction, speed]) },
    { |ticks, direction, speed| shuttle.add([ticks, direction, speed]) },
    { |name, state| buttons.add([name, state]) });
secondary = MCS3(NetAddr.langPort,
    jogAction: { secondaryCount = secondaryCount + 1 });
ignoredSource = MCS3(NetAddr.langPort, NetAddr("192.0.2.1", nil),
    jogAction: { filteredCount = filteredCount + 1 });
ignoredPort = MCS3(otherPort,
    jogAction: { filteredCount = filteredCount + 1 });

checks = OSCFunc({ |msg|
    switch(msg[1],
        1, {
            assert.value(jog.asArray == [[3, 1, 120.0], [-2, -1, 80.0], [0, 0, 0.0]],
                "signed jog motion, stop, and malformed message filtering");
            assert.value(shuttle.asArray == [
                [0, 1, 60.0], [2, 1, 60.0], [-1, -1, 15.0], [0, 0, 0.0]
            ], "shuttle rate update, positive/negative ticks, and stop");
            assert.value(buttons.size == 66, "all 22 buttons press/repeat/release");
            MCS3.buttonNames.do { |name, index|
                assert.value(buttons.copyRange(index * 3, (index * 3) + 2).asArray ==
                    [[name, 1], [name, 2], [name, 0]], "button " ++ name);
                assert.value(primary.buttonState(name) == 0, "released state " ++ name);
            };
            assert.value(primary.jogTicks == 0 and: { primary.jogDirection == 0 }
                and: { primary.jogSpeed == 0 }, "jog stopped state");
            assert.value(primary.shuttleTicks == 0 and: { primary.shuttleDirection == 0 }
                and: { primary.shuttleSpeed == 0 }, "shuttle centered state");
            assert.value(secondaryCount == 3, "independent second receiver");
            assert.value(filteredCount == 0, "source and receiving port filtering");
            CmdPeriod.run; // The surviving receiver must still work after Stop.
            primary.free;
            primary.free; // Cleanup is idempotent.
            assert.value(primary.isRunning.not, "primary freed");
            "MCS3_STAGE1_OK".postln;
        },
        2, {
            assert.value(jog.size == 3 and: { shuttle.size == 4 } and: { buttons.size == 66 },
                "freed instance receives no callbacks");
            assert.value(secondaryCount == 4,
                "CmdPeriod preserves receiver; free does not remove another instance");
            secondary.free;
            ignoredSource.free;
            ignoredPort.free;
            checks.free;
            "MCS3_TEST_OK".postln;
            0.exit;
        }
    );
}, '/mcs3/test/check', recvPort: NetAddr.langPort).fix;
"MCS3_READY".postln;
)
