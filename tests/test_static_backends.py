import os

import pytest


def test_static_backends_on_solidity(tmp_path):
    solc = os.environ.get("GPTSCAN_TEST_SOLC")
    if not solc:
        pytest.skip("set GPTSCAN_TEST_SOLC to a local solc binary")
    pytest.importorskip("falcon")
    pytest.importorskip("slither")
    from crytic_compile import CryticCompile
    from falcon import Falcon
    from slither import Slither

    from src import falcon_adapter, slither_adapter, static_check

    source = tmp_path / "CheckerFixture.sol"
    source.write_text(
        """
interface Recorder {
    function record(uint256 value) external;
    function recordAddress(address value) external;
    function recordThree(uint256 a, uint256 b, uint256 c) external;
    function recordFour(uint256 a, uint256 b, uint256 c, uint256 d) external;
    function mint(uint256 quantity) external;
}

contract CheckerFixture {
    uint256 shares;
    Recorder recorder;

    function dependency(uint256 input) external pure returns (uint256) {
        uint256 middle = input + 1;
        uint256 result = middle + 1;
        uint256 independent = 1;
        return result + independent;
    }

    function dependency(address account) external pure returns (address) {
        return account;
    }

    function assign(uint256 quantity) external {
        // A multibyte source character verifies byte offsets: α.
        shares = quantity + 1;
    }

    function issue(uint256 quantity) external {
        recorder.mint(quantity);
    }

    function issueInternal(uint256 quantity) external {
        mint(quantity);
    }

    function mint(uint256 quantity) internal {
        shares += quantity;
    }

    function fromInput(uint256 input) external {
        recorder.record(input);
    }

    function fromConstant() external {
        recorder.record(1);
    }

    function fromGasPrice() external {
        recorder.record(tx.gasprice);
    }

    function fromComputedGasPrice() external {
        uint256 amount = tx.gasprice + 1;
        recorder.record(amount);
    }

    function fromValue() external payable {
        recorder.record(msg.value);
    }

    function fromSender() external {
        recorder.recordAddress(msg.sender);
    }

    function three(uint256 input) external {
        recorder.recordThree(input, 1, 2);
    }

    function four(uint256 input) external {
        recorder.recordFour(1, input, 2, 3);
    }
}
""",
        encoding="utf-8",
    )
    cases = [
        ("find_data_dependency", ("input", "result", "dependency"), True),
        ("find_data_dependency", ("input", "independent", "dependency"), False),
        ("find_data_dependency", ("missing", "result", "dependency"), False),
        ("first_deposit_check", ("pool", "quantity", "shares", "assign"), True),
        ("first_deposit_check", ("pool", "missing", "shares", "assign"), False),
        ("first_deposit_check", ("pool", "quantity", "shares", "issue"), True),
        ("first_deposit_check", ("pool", "quantity", "shares", "issueInternal"), True),
        ("is_arg_taint", ("record", 0, "fromInput"), True),
        ("is_arg_taint", ("record", 0, "fromConstant"), False),
        ("is_arg_taint", ("record", 0, "fromGasPrice"), False),
        ("is_arg_taint", ("record", 0, "fromComputedGasPrice"), False),
        ("is_arg_taint", ("record", 0, "fromValue"), True),
        ("is_arg_taint", ("recordAddress", 0, "fromSender"), False),
        ("is_arg_taint", ("recordThree", 1, "three"), True),
        ("is_arg_taint", ("recordFour", 0, "four"), True),
    ]
    for adapter, analyzer in ((falcon_adapter, Falcon), (slither_adapter, Slither)):
        analysis = analyzer(CryticCompile(str(source), solc=solc), disallow_partial=True)
        for checker, args, expected in cases:
            assert getattr(adapter, checker)(*args, analysis) is expected, (
                adapter.__name__, checker, args
            )
        if adapter is slither_adapter:
            overloads = sorted(
                (
                    fn for contract in analysis.contracts
                    for fn in contract.functions_declared if fn.name == "dependency"
                ),
                key=lambda fn: fn.source_mapping.lines[0],
            )
            assert len(overloads) == 2
            assert [
                adapter.find_data_dependency(
                    "input", "result",
                    static_check.FunctionLocation("dependency", source.name, fn.source_mapping.lines[0]),
                    analysis,
                )
                for fn in overloads
            ] == [True, False]
