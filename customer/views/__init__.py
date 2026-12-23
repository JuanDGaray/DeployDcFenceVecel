from .auth_views import home, signup, signin, closeSession, custom_404_view
from .home_views import my_space
from .customer_views import (customers, detail_customer, edit_customer, delete_customer, get_client_emails, emails_sent_to_client_view,
                              send_proposal_email, reply_email, mark_email_as_read, download_email_attachment, send_invoice_email)
from .search_views import search_customers, check_email_exists, search_projects
from .projects_views  import (  delete_budget, delete_invoice, duplicate_project,create_copy_budget,
                                changePaidInvoice, select_Manager, assign_accounting_manager, assign_project_manager,
                                add_comment, view_changeOrder,chat_with_groq, pdf_proposal, new_change_order, 
                                delete_proposal, delete_project, projects, aiaInvoice10, aiaInvoice5, MdcpInvoice, 
                                updateMdcpInvoice, BroadInvoice10, GcBroDadeInvoice, view_invoice,  detail_project, new_budget, view_budget, generate_pdf,       
                                view_budgetSimple, delete_budget,  edit_budget, delete_invoice, create_project, edit_project,
                                project_history, close_project, cancel_proposal, cancel_project, cost_breakdown, change_proposal_budget)

from .production_views import production, production_project, setDateInProduction, save_gantt_data, save_real_cost_by_items, update_project_production, close_production, update_real_cost_item, delete_real_cost_item, production_cost_sheet, production_cost_sheet_xlsx, production_cost_sheet_pdf
from .sales_manager_views import assign_sales_manager
from .settings_views import settings, add_user_post, delete_user, update_user_roles
from .bug_views import (
    bug_list, bug_create, bug_detail, bug_attachment, bug_update_status, bug_assign, bug_toggle_payment_lock,
    bug_comment, bug_checklist_add, bug_checklist_update, bug_checklist_delete,
)
from .metrics_views import metrics, cost_trend, project_status_distribution, sales_performance_view, projects_by_creation_date, proposals_donut_chart
from .team_views import active_users_view, user_detail_view, user_activity_history_api
from .admin_views import completed_projects_dashboard, completed_projects_dashboard_data, get_project_details_ajax, export_completed_projects_data
from .utils_get import *
from .planning_accounting import *


    