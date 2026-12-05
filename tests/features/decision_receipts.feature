Feature: A decision always ends, so a standing run's queue never wedges
  A standing run decides one item at a time, in the order they arrived. A decision
  that never ends holds every item behind it. Whatever goes wrong inside a decision,
  it ends with a receipt before the worker's time runs out, the engine it used is free
  for the next one, and the step it was on is in the log.

  Scenario: A decision that blocks the worker still ends with a failed receipt and the next decision runs
    Given a standing run with an item waiting to be decided
    When its decision blocks the worker until its time is nearly gone
    Then the decision ends with a failed receipt before the worker's limit
    And the log names each step the decision reached
    And the next item sent is decided and the decision completes

  Scenario: An engine left owned by a worker that died is taken over and the takeover is recorded
    Given a standing run whose engine was left owned by a worker that died long ago
    When the next decision is processed
    Then the decision completes
    And the engine records whose ownership ended, how old it was and why
    And the takeover is in the log

  Scenario: An engine owned by a worker that may still be alive is not taken over
    Given a standing run whose engine is owned by a worker that started a moment ago
    When the next decision is processed with little time left
    Then the decision ends with a failed receipt saying no provider call was made
    And the engine is still owned by that worker

  Scenario: A provider call is bounded by a total deadline
    Given a decision provider whose reply trickles in slower than the call's total deadline
    When the provider is asked for a decision
    Then the call ends at the total deadline

  Scenario: A provider call still running near the decision's deadline is stopped and settled failed
    Given a standing run whose provider never answers
    When a decision is processed with little time left
    Then the decision ends with the provider's failed receipt before its deadline
    And the same item sent again is refused without a second provider call
