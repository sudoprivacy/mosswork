# Models, employees and access

## Add and verify a model

1. Configure a provider in the model management page under **Admin**. Enter the provider's service URL, authentication details and model ID as required.
2. Enable and test the chat model. Configure text, vision and retrieval models for their intended use.
3. Edit the employee in user management or open their settings from the company structure view. In model settings, select available chat models and save. New employees start without model access. Model IDs shared by different providers are assigned separately.
4. In an employee account, check the available models under **Tasks** and submit a simple request. If it fails, check provider connectivity and quota as well as employee access.

Use **Token usage** to review recorded model usage within your permissions. Model availability depends on current grants, configuration and provider status.

![Available chat models and preset providers on the model configuration page](/guides/admin-models-zh.jpg)

![The Edit user panel in user management with one chat model selected](/guides/employee-access-zh.jpg)

## Assign resources by department and employee

1. In user management under **Admin**, prepare employee accounts and set their roles, departments and positions.
2. For managed expert assignments, choose the administrator whose installed resources will be used in the company structure view. Set the experts and skills available for assignment in each department.
3. Open expert or skill management on the employee's row. Select the resources and save. Department scope determines the choices, and access is granted when the employee assignment is saved.
4. Review model and knowledge base access separately. Underlying tools and credentials also have their own access rules.
5. Verify the tasks list, skills, models and documents from an employee account. If the client shows a company configuration notice, apply it and recheck the menus.

Review department scope and individual assignments after a transfer. After access is revoked, the server checks subsequent calls against the latest grants.

See [Expert and skill assignments in Chinese](https://github.com/sudoprivacy/mosswork/blob/main/docs/expert-assignments.md) and [Knowledge bases and citations](/en/docs/guides/knowledge).
