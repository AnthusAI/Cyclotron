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
    And the same item sent again is tried again with a second provider call

  Scenario: A decision is not started without time for its provider call
    Given a standing run with an item waiting to be decided
    When the worker has only its wrap-up and settle time left, and less than the provider's own limit
    Then the decision is left queued and unclaimed for a fresh worker
    And no provider call is made

  Scenario: A decision that keeps failing is tried again a bounded number of times
    Given a standing run whose provider always fails
    When the same item is sent again after each failure, under a new request id each time
    Then each of the first three attempts makes one provider call and ends with the provider's failed receipt
    And the fourth is refused without a provider call, saying it needs an operator retry

  Scenario: A completed decision is never paid for twice
    Given a standing run with an item that was decided
    When the same item is sent again under a new request id
    Then the decision completes without a second provider call

  Scenario: An error after the worker claims a decision still ends it with a failed receipt and the queue moves on
    Given a standing run where the worker hits an error right after claiming a decision
    When that decision is processed
    Then the decision ends with one failed receipt that names the kind of error and nothing from the item
    And the next item sent is decided and the decision completes

  Scenario: A claim whose worker ended without a receipt is ended as failed by the sweep and the queue drains
    Given a standing run whose first decision was claimed by a worker that died long ago, with another item waiting
    When the sweep runs
    Then the dead claim ends as failed, recording the prior owner, its age and that the sweep ended it
    And the item that was waiting is decided and the decision completes

  Scenario: A claim younger than the worker can live is left alone by the sweep
    Given a standing run whose first decision was claimed by a worker a moment ago, with another item waiting
    When the sweep runs
    Then the claim is still running and the item behind it is still waiting

  Scenario: A provider account failure is not a strike against the decision
    Given a standing run whose provider account is out of funds
    When the same item is sent again after each failure, under a new request id each time
    Then every attempt makes one provider call and ends with the provider's failed receipt
    And no attempt is refused for needing an operator retry
    And the log names each failure's class and status without its text

  Scenario: An engine status read that never finishes fails fast and names its step
    Given a standing run with an item waiting to be decided
    When the engine's status read never finishes
    Then the decision ends with a failed receipt saying the status could not be read in time
    And the log names the status step

