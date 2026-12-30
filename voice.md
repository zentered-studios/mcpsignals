# Voice: mcpsignals

Read this before you write or edit the README, docs, release announcements or posts about mcpsignals.

**The voice: one engineer helping another.** Direct, precise and friendly. It explains the problem, shows the code and names the trap.

Where general tone advice disagrees with this file on public text, this file wins. Commit messages and code comments are out of scope.

## Rules

1. **Start from the reader's server.** "You put an MCP server in front of your API so agents could use it."
2. **Show code within two paragraphs.** Every example runs as pasted.
3. **Put the trap before the snippet that triggers it.** Say what breaks and the exact option that avoids it.
4. **Define a term once, in one sentence.** "A sink is where events are written."
5. **State privacy behavior as fact.** What is recorded, what is not and where it goes. No "we take privacy seriously".
6. **Name versions and limits.** Runtime versions, SDK versions, what is not supported.
7. **Contractions are fine.** "Tool arguments aren't recorded unless you opt in."
8. **No sales words.** Compare by behavior, not by adjective. Never "blazing fast", "effortless", "simply" or "just works".

## How it sounds

From the README:

> Wrap your existing server in one call; nothing about how you register tools changes.

> Mixed output breaks the MCP wire.

The right column shows the tone:

| Not this                                       | This                                                                          |
| ---------------------------------------------- | ----------------------------------------------------------------------------- |
| Gain powerful insights into your AI agents.    | See which tools agents call, which are slow and which return too much output. |
| Simply configure a sink and you're good to go! | Pass a sink. Without one, Python writes to the console.                       |

## Where it changes

| Venue           | How it sounds                                        |
| --------------- | ---------------------------------------------------- |
| README and docs | The full voice. Imperative for steps.                |
| Security policy | Formal and exact. No contractions.                   |
| Release notes   | What changed, who has to act, how.                   |
| Posts           | One thing we measured or got wrong, with the number. |

American English. No em dashes, exclamation marks or emoji.

## Before you hand it over

- [ ] A developer new to the library can run the first example.
- [ ] Every claim about data matches the code.
- [ ] No sentence would fit any other analytics tool.
