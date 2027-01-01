import json
import hashlib


def msg(k):
    if k in "CGN":
        return dict(
            role="assistant",
            content=None,
            tool_calls=[
                dict(
                    id=k * 6,
                    type="function",
                    function=dict(
                        name="lookup",
                        arguments="{}"
                    )
                )
            ]
        )

    sizes = dict(
        A=13,
        B=5,
        E=4,
        H=13889,
        I=14,
        J=8,
        K=1713,
        L=415,
        T=30389,
        U=2246,
        V=419
    )

    n = sizes.get(k, 6)

    s = hashlib.shake_256(
        k.encode()
    ).hexdigest(n)[:n]

    if k == "U":
        s = (
            s[:1889]
            + msg("L")["content"][95:333]
            + s[2127:]
        )

    if k in "DHTO":
        return dict(
            role="tool",
            content=s,
            tool_call_id=dict(
                D="C",
                H="G",
                T="G",
                O="N"
            )[k] * 6
        )

    return dict(
        role=(
            "system"
            if k == "A"
            else "assistant"
            if k in "EI"
            else "user"
        ),
        content=s
    )


tools = [
    dict(
        type="function",
        function=dict(
            name="lookup",
            description="read a record",
            parameters=dict(
                type="object",
                properties={}
            )
        )
    )
]

cases = {}

for case in "ABC":
    c = case == "C"

    seq = [
        "AB",
        "ABCD",
        "ABCDEF"
    ] + (
        [
            "ABCDEFGTK",
            "ALGTMU",
            "AVMW"
        ]
        if c
        else [
            "ABCDEFGH",
            "ABCDEFGHIJK",
            "ALIJM"
        ]
    )

    seq.append(seq[-1] + "NO")

    for k in ("XYZ1" if c else "PQRS"):
        seq.append(seq[-1] + "E" + k)

    cases[case] = []

    for i, row in enumerate(seq, 1):
        body = dict(
            model="xl-chat",
            messages=list(map(msg, row)),
            stream=True,
            stream_options=dict(
                include_usage=True
            ),
            tool_choice="auto",
            tools=tools,
            max_completion_tokens=512
        )

        size = len(
            json.dumps(
                body,
                separators=(",", ":")
            ).encode()
        )

        expected = (
            [
                349, 539, 612,
                32927, 33642, 833,
                1023, 1096, 1169,
                1242, 1315
            ]
            if c
            else [
                349, 539, 612,
                14685, 16512, 879,
                1069, 1142, 1215,
                1288, 1361
            ]
        )

        assert size == expected[i - 1]

        branch = (
            "xl_mock_case_"
            + case
            + (
                "_B2_0001"
                if case == "B" and i >= 6
                else "_B1_0001"
            )
        )

        cases[case].append(
            dict(
                index=i,
                branch=branch,
                summary=row[-1] in "KU",
                bytes=size,
                body=body
            )
        )

assert len(cases) == 3

assert sum(
    len(frames)
    for frames in cases.values()
) == 33

assert [
    x["body"] for x in cases["A"]
] == [
    x["body"] for x in cases["B"]
]

assert [
    x["index"]
    for x in cases["C"]
    if x["summary"]
] == [4, 5]

if __name__ == "__main__":
    with open(
        "xiaolan_compaction_samples.json",
        "w",
        encoding="utf-8"
    ) as f:
        json.dump(
            cases,
            f,
            ensure_ascii=False,
            indent=2
        )

    print("33 requests verified")
    print("A/B request bodies identical")
    print("C double compaction verified")
