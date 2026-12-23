Feature: A retraining task cannot go quiet
  A task that waits on a provider that never answers must fail loudly, and the run must keep its history of the failure,
  instead of holding the cluster for hours with nothing in its log.

  Scenario: The optimizer never answers
    Given an optimizer request that never returns
    When the optimizer is asked under a deadline
    Then the request fails with a recorded timeout
    And the event loop was free while it waited

  Scenario: The whole task outlives its deadline
    Given a task stuck in a call that never returns
    When the task's deadline passes
    Then the failure is recorded
    And the process leaves with a failing status
