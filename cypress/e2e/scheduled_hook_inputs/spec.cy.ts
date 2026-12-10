const login = () =>
  cy.request({
    method: 'POST',
    url: '/login',
    form: true,
    body: { username: 'alice', password: 'alice' }
  });

describe('Scheduled prompt after-hook inputs', () => {
  beforeEach(() => {
    login();
    cy.visit('/');
    cy.intercept('POST', '**/project/scheduled-tasks').as('createTask');
  });

  // Dialog mount animations stay frozen at opacity 0 in headless Cypress
  // Electron (existing gallery specs hit the same wall locally), so actions
  // inside dialogs use force and visibility is asserted by existence.
  it('submits per-hook inputs and passes them to the hook on run', () => {
    cy.get('button[aria-label="Scheduled prompts"]').click();
    cy.contains('button', 'New schedule').click();
    cy.contains('[role="dialog"]', 'Create scheduled prompt').should('exist');

    cy.get('#scheduled-task-prompt').type('Summarize inbox e2e', {
      force: true
    });
    cy.get('#scheduled-task-hook-email').click({ force: true });

    cy.get('#scheduled-task-hook-email-to').type('chef@example.com', {
      force: true
    });
    cy.get('#scheduled-task-hook-email-cc').type('team@example.com', {
      force: true
    });

    cy.contains('button', 'Submit').click({ force: true });
    cy.wait('@createTask')
      .its('request.body')
      .should('deep.include', {
        afterHookInputs: {
          email: { to: 'chef@example.com', cc: 'team@example.com' }
        }
      });

    cy.contains('Summarize inbox e2e').should('exist');
    cy.contains('button', 'Run now').click({ force: true });

    cy.readFile('cypress/e2e/scheduled_hook_inputs/hook_calls.jsonl', {
      timeout: 30000
    })
      .should('contain', '"to": "chef@example.com"')
      .and('contain', '"cc": "team@example.com"')
      .and('contain', '"status": "success"')
      .and('contain', 'Echo: Summarize inbox e2e');
  });

  it('rejects creating a task without the required email input', () => {
    // The dialog blocks submit via HTML5 validation, so exercise the API
    // contract directly: the server must 422 a missing required input.
    cy.request({
      method: 'POST',
      url: '/project/scheduled-tasks',
      failOnStatusCode: false,
      body: {
        prompt: 'Missing recipient e2e',
        cron: '0 9 * * *',
        timezone: 'UTC',
        afterHooks: ['email'],
        afterHookInputs: { email: { cc: 'team@example.com' } }
      }
    })
      .its('status')
      .should('eq', 422);
  });
});
